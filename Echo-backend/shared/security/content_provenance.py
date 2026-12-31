"""Structured source markers shared by Chat context and the Agent trust gate."""

from dataclasses import dataclass


@dataclass(frozen=True)
class UntrustedSource:
    """Provenance of untrusted content participating in the current turn."""

    source_type: str
    source_ref: str = ""
    tool_call_id: str = ""

    def to_payload(self) -> dict[str, str]:
        return {
            "source_type": self.source_type,
            "source_ref": self.source_ref,
            "tool_call_id": self.tool_call_id,
        }
