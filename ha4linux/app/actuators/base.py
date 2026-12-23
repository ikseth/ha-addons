from abc import ABC, abstractmethod
from typing import Any


class Actuator(ABC):
    id: str

    def describe(self) -> dict[str, Any]:
        return {}

    def required_scope(self, action: str, params: dict[str, Any]) -> str:
        """Token scope an action needs: ``status`` only reads, the rest acts."""
        return "read" if str(action).strip().lower() == "status" else "action"

    @abstractmethod
    def execute(self, action: str, params: dict[str, Any]) -> dict[str, Any]:
        raise NotImplementedError
