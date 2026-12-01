"""Optional embedding extension point; no embedding implementation is required."""

from abc import ABC, abstractmethod


class EmbeddingModelABC(ABC):
    """Application-owned embeddings for conservative duplicate-candidate diagnostics."""

    @abstractmethod
    async def embed(self, texts: list[str]) -> list[list[float]]:
        """Return one finite, nonzero vector per text."""
