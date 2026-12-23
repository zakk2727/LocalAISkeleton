from typing import List, Dict, Any
from dataclasses import dataclass
from enum import Enum

class CompressionLevel(Enum):
    RAW = "raw"
    SUMMARIZED = "summarized"
    SELECTED = "selected"

@dataclass
class ContextSegment:
    id: str
    content: str
    level: CompressionLevel
    original_index: int
    token_count: int
    compressed_count: int

@dataclass
class ContextMetrics:
    total_raw_tokens: int
    total_compressed_tokens: int
    efficiency_ratio: float
    warning_level: str

class ContextProcessor:
    def __init__(self, max_tokens: int = 131072):
        self.max_tokens = max_tokens

    def estimate_tokens(self, text: str) -> int:
        # Standard heuristic for token counting
        return len(text.split()) * 1.3

    def process_context(self, raw_messages: List[Dict[str, Any]]) -> tuple[List[ContextSegment], ContextMetrics]:
        segments = []
        total_raw = 0
        total_compressed = 0
        
        for i, msg in enumerate(raw_messages):
            content = msg.get("content") or ""
            count = self.estimate_tokens(content)
            total_raw += count
            
            # Logic:
            # - Last 4 are 'RAW'
            # - Older ones are 'SUMMARIZED'
            if i >= len(raw_messages) - 4:
                level = CompressionLevel.RAW
                comp_count = count
            else:
                level = CompressionLevel.SUMMARIZED
                # Simulating compression
                comp_count = int(count * 0.6)
            
            segments.append(ContextSegment(
                id=str(i),
                content=content,
                level=level,
                original_index=i,
                token_count=count,
                compressed_count=comp_count
            ))
            total_compressed += comp_count

        efficiency = (total_compressed / total_raw) if total_raw > 0 else 1.0
        
        warning = "low"
        if total_compressed > (self.max_tokens * 0.8):
            warning = "high"
        elif total_compressed > (self.max_tokens * 0.5):
            warning = "medium"

        metrics = ContextMetrics(
            total_raw_tokens=total_raw,
            total_compressed_tokens=total_compressed,
            efficiency_ratio=efficiency,
            warning_level=warning
        )
        
        return segments, metrics
