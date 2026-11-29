import json
import math
import os
import re
import logging
from collections import Counter
from typing import List, Dict, Any
from backend.app.core.config import settings

try:
    import chromadb
except ImportError:
    chromadb = None

logger = logging.getLogger(__name__)

_TOKEN_RE = re.compile(r"[a-z0-9_]+")


def _tokenize(text: str) -> List[str]:
    return _TOKEN_RE.findall(text.lower())


class LightweightVectorStore:
    """
    Pure-Python TF-IDF cosine similarity vector store with JSON persistence.
    Used automatically in lightweight serverless environments (e.g. Vercel)
    where chromadb / PyTorch exceed bundle size limits.
    """

    def __init__(self, persist_dir: str):
        self.persist_dir = persist_dir
        os.makedirs(self.persist_dir, exist_ok=True)
        self.store_path = os.path.join(self.persist_dir, "lightweight_vectors.json")
        self.chunks: Dict[str, Dict[str, Any]] = {}
        self._load()

    def _load(self):
        if os.path.exists(self.store_path):
            try:
                with open(self.store_path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                if isinstance(data, dict):
                    self.chunks = data
            except Exception as e:
                logger.warning(f"Could not load lightweight vector store: {e}")

    def _save(self):
        try:
            with open(self.store_path, "w", encoding="utf-8") as f:
                json.dump(self.chunks, f)
        except Exception as e:
            logger.warning(f"Could not persist lightweight vector store: {e}")

    def upsert(self, chunks: List[Dict[str, Any]]):
        for chunk in chunks:
            self.chunks[chunk["id"]] = {
                "id": chunk["id"],
                "document_id": chunk["document_id"],
                "document_name": chunk["document_name"],
                "page_number": int(chunk["page_number"]),
                "chunk_index": int(chunk["chunk_index"]),
                "text": chunk["text"],
            }
        self._save()

    def delete_document(self, doc_id: str):
        to_delete = [cid for cid, c in self.chunks.items() if c.get("document_id") == doc_id]
        for cid in to_delete:
            del self.chunks[cid]
        if to_delete:
            self._save()

    def count(self) -> int:
        return len(self.chunks)

    def search(self, query: str, top_k: int = 4) -> List[Dict[str, Any]]:
        if not self.chunks:
            return []

        q_tokens = _tokenize(query)
        if not q_tokens:
            return []

        docs = list(self.chunks.values())
        n_docs = len(docs)
        doc_tokens_list = [_tokenize(d["text"]) for d in docs]

        # Compute document frequency
        df: Counter = Counter()
        for tokens in doc_tokens_list:
            df.update(set(tokens))

        def tfidf_vec(tokens: List[str]) -> Dict[str, float]:
            tf = Counter(tokens)
            total = len(tokens) or 1
            vec: Dict[str, float] = {}
            for term, freq in tf.items():
                idf = math.log((n_docs + 1) / (df.get(term, 0) + 1)) + 1.0
                vec[term] = (freq / total) * idf
            return vec

        q_vec = tfidf_vec(q_tokens)
        q_norm = math.sqrt(sum(v * v for v in q_vec.values())) or 1.0

        scored = []
        for doc, tokens in zip(docs, doc_tokens_list):
            d_vec = tfidf_vec(tokens)
            dot = sum(q_vec[t] * d_vec.get(t, 0.0) for t in q_vec)
            d_norm = math.sqrt(sum(v * v for v in d_vec.values())) or 1.0
            cos_sim = dot / (q_norm * d_norm)
            # Boost exact phrase/code matches slightly for technical SRE queries
            text_lower = doc["text"].lower()
            query_lower = query.lower()
            if any(tok in text_lower for tok in q_tokens if len(tok) > 4 and "_" in tok):
                cos_sim = min(1.0, cos_sim + 0.15)
            if query_lower in text_lower:
                cos_sim = min(1.0, cos_sim + 0.2)
            scored.append((cos_sim, doc))

        scored.sort(key=lambda x: x[0], reverse=True)
        results = []
        for score, doc in scored[:top_k]:
            results.append({
                "document_id": doc["document_id"],
                "document_name": doc["document_name"],
                "page_number": int(doc["page_number"]),
                "chunk_index": int(doc["chunk_index"]),
                "text": doc["text"],
                "relevance_score": round(max(0.0, min(1.0, score)), 4),
            })
        return results


class VectorService:
    _instance = None

    def __init__(self):
        self.persist_dir = settings.PERSIST_DIR
        os.makedirs(self.persist_dir, exist_ok=True)
        self.collection_name = "titancloud_runbooks"
        self.backend_type = "chromadb"
        self.collection = None
        self.lightweight_store = None

        if chromadb is not None:
            try:
                self.embedding_function = self._init_embedding_function()
                self.client = chromadb.PersistentClient(path=self.persist_dir)
                self.collection = self.client.get_or_create_collection(
                    name=self.collection_name,
                    embedding_function=self.embedding_function,
                    metadata={"hnsw:space": "cosine"},
                )
                logger.info(f"VectorService initialized (ChromaDB). Collection items: {self.collection.count()}")
                return
            except Exception as e:
                logger.warning(f"ChromaDB unavailable ({e}). Using LightweightVectorStore.")

        self.backend_type = "lightweight_tfidf"
        self.lightweight_store = LightweightVectorStore(self.persist_dir)
        logger.info(f"VectorService initialized (LightweightVectorStore). Items: {self.lightweight_store.count()}")

    def _init_embedding_function(self):
        try:
            from chromadb.utils import embedding_functions
            logger.info(f"Loading SentenceTransformer: {settings.EMBEDDING_MODEL_NAME}")
            return embedding_functions.SentenceTransformerEmbeddingFunction(
                model_name=settings.EMBEDDING_MODEL_NAME
            )
        except Exception as e:
            logger.warning(f"Could not load SentenceTransformer ({e}). Falling back to Chroma DefaultEmbeddingFunction.")
            try:
                from chromadb.utils import embedding_functions
                return embedding_functions.DefaultEmbeddingFunction()
            except Exception as e2:
                logger.error(f"Fallback embedding function also failed: {e2}")
                return None

    def add_chunks(self, chunks: List[Dict[str, Any]]):
        if not chunks:
            return

        if self.lightweight_store is not None:
            self.lightweight_store.upsert(chunks)
            return

        ids = [chunk["id"] for chunk in chunks]
        documents = [chunk["text"] for chunk in chunks]
        metadatas = [{
            "document_id": chunk["document_id"],
            "document_name": chunk["document_name"],
            "page_number": int(chunk["page_number"]),
            "chunk_index": int(chunk["chunk_index"]),
        } for chunk in chunks]

        batch_size = 200
        for i in range(0, len(ids), batch_size):
            end = i + batch_size
            self.collection.upsert(
                ids=ids[i:end],
                documents=documents[i:end],
                metadatas=metadatas[i:end],
            )
        logger.info(f"Upserted {len(chunks)} chunks into ChromaDB.")

    def delete_document(self, doc_id: str):
        if self.lightweight_store is not None:
            self.lightweight_store.delete_document(doc_id)
            return
        try:
            self.collection.delete(where={"document_id": doc_id})
            logger.info(f"Deleted chunks for document {doc_id} from ChromaDB.")
        except Exception as e:
            logger.warning(f"Error deleting chunks for {doc_id}: {e}")

    def search(self, query: str, top_k: int = 4) -> List[Dict[str, Any]]:
        if self.lightweight_store is not None:
            return self.lightweight_store.search(query, top_k=top_k)

        if self.collection.count() == 0:
            return []

        k = min(top_k, self.collection.count())
        results = self.collection.query(
            query_texts=[query],
            n_results=k,
            include=["documents", "metadatas", "distances"],
        )

        retrieved_chunks = []
        if results and "documents" in results and results["documents"]:
            docs = results["documents"][0]
            metas = results["metadatas"][0]
            distances = results["distances"][0] if "distances" in results else [0.0] * len(docs)

            for doc_text, meta, dist in zip(docs, metas, distances):
                similarity = max(0.0, min(1.0, 1.0 - (dist / 2.0)))
                retrieved_chunks.append({
                    "document_id": meta.get("document_id", ""),
                    "document_name": meta.get("document_name", "Runbook"),
                    "page_number": int(meta.get("page_number", 1)),
                    "chunk_index": int(meta.get("chunk_index", 0)),
                    "text": doc_text,
                    "relevance_score": round(similarity, 4),
                })

        return retrieved_chunks

    def count(self) -> int:
        if self.lightweight_store is not None:
            return self.lightweight_store.count()
        return self.collection.count()

    def get_health(self) -> Dict[str, Any]:
        try:
            count = self.count()
            return {
                "status": "connected",
                "backend": self.backend_type,
                "collection": self.collection_name,
                "total_chunks": count,
                "persist_dir": self.persist_dir,
            }
        except Exception as e:
            return {
                "status": "error",
                "error": str(e),
            }


_vector_service_instance = None


def get_vector_service() -> VectorService:
    global _vector_service_instance
    if _vector_service_instance is None:
        _vector_service_instance = VectorService()
    return _vector_service_instance
