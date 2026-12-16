"""本地哈希向量嵌入模块。"""

import hashlib
import math
import re


class HashEmbeddings:
    """稳定的本地检索向量，避免模型下载和重型推理阻塞。"""

    def __init__(self, dimensions: int = 768):
        self.dimensions = dimensions

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        return [self._embed(text) for text in texts]

    def embed_query(self, text: str) -> list[float]:
        return self._embed(text)

    def _embed(self, text: str) -> list[float]:
        vector = [0.0] * self.dimensions
        features = self._features(text)

        for feature in features:
            digest = hashlib.blake2b(feature.encode("utf-8", errors="ignore"), digest_size=8).digest()
            value = int.from_bytes(digest, "little", signed=False)
            index = value % self.dimensions
            sign = 1.0 if value & (1 << 63) else -1.0
            vector[index] += sign

        norm = math.sqrt(sum(item * item for item in vector)) or 1.0
        return [item / norm for item in vector]

    def _features(self, text: str) -> list[str]:
        normalized = (text or "").lower()
        tokens = re.findall(r"[a-z0-9_./:-]+|[\u4e00-\u9fff]", normalized)
        compact = re.sub(r"\s+", "", normalized)

        features = list(tokens)
        max_chars = min(len(compact), 3000)
        for size in (2, 3):
            for index in range(max(0, max_chars - size + 1)):
                features.append(compact[index:index + size])

        return features or ["empty"]
