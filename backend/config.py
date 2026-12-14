from pydantic import BaseModel
from typing import List, Optional

class ModelInstance(BaseModel):
    name: str
    base_url: str
    model_id: str
    temperature: float = 0.7
    top_p: float = 0.9
    max_context: int = 131072  # Default context window
    # Additional parameters can be added here

class Config(BaseModel):
    # List of available llama.cpp instances
    instances: List[ModelInstance] = [
        ModelInstance(
            name="ARIA-27B-Multimodal",
            base_url="http://llama-cpp-server:8080/v1",
            model_id="ARIA-27B-Multimodal"
        ),
        # Add more instances as needed
    ]

# Global config instance
settings = Config()
