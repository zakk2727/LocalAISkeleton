export type Context_Metrics = {
    total_raw_tokens: number;
    total_compressed_tokens: number;
    efficiency_ratio: number;
    warning_level: 'low' | 'medium' | 'high';
}

export type ContextSegment = {
    id: string;
    content: string;
    level: 'raw' | 'summarized' | 'selected';
    original_index: number;
    token_count: number;
    compressed_count: number;
};

export type ContextState = {
    segments: ContextSegment[];
    active_count: number;
    is_expanded: boolean;
    metrics: Context_Metrics;
};
/*
export type ChatMessage = {
    id: string;
    role: 'user' | 'assistant';
    content: string;
    timestamp: number;
};
*/
export interface ToolCall {
  id: string;
  name: string;
  arguments: string;
}

export interface ChatMessage {
  role: 'user' | 'assistant' | 'system';
  content: string;
  reasoning?: string;
  toolCalls?: ToolCall[];
  isProactive?: boolean;
}
