from typing import List, Dict
from dataclasses import dataclass
from processor.processor import ContextProcessor

@dataclass
class MessageState:
    id: str
    role: str
    content: str
    # Track which segment of the "compressed" context this message maps to
    mapping_index: int 

class ContextStateManager:
    def __init__(self):
        self.raw_history: List[Dict] = []
        self.current_context_data: Dict = {}

    def add_message(self, role: str, content: str):
        msg_id = len(self.raw_history)
        self.raw_history.append({
            "id": msg_id,
            "role": role,
            "content": content
        })

    def get_current_state(self):
        # This is called to update the view on every new chunk/message
        processor = ContextProcessor()
        self.current_context_data = processor.process_context(self.raw_history)
        return self.current_context_data
