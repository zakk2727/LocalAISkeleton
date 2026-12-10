import { create } from 'zustand';
import { ChatMessage, ContextState } from '../types';

export interface ConversationSummary {
  session_id: string;
  user_id: string;
  source: string;
  name: string | null;
  started_at: string | null;
  last_turn_at: string | null;
  metadata?: Record<string, any>;
}

interface ChatState_Props {
  sessionId: string | null;
  conversations: ConversationSummary[];
  messages: ChatMessage[];
  context: ContextState;
  currentMessageIndex: number;
  socket: WebSocket | null;
  isConnected: boolean;
  isStreaming: boolean;
  awaitingClarification: boolean;
  isCompacting: boolean;
  lastCompactionStats: {
    strategy: string;
    before_tokens: number;
    after_tokens: number;
    tokens_saved: number;
  } | null;

  connect: () => void;
  sendMessage: (prompt: string, modelName: string) => void;
  cancelGeneration: () => void;
  compactContext: (modelName?: string) => void;
  addMessage: (message: ChatMessage) => void;
  setContext: (context: ContextState) => void;
  toggleContextExpansion: () => void;

  fetchConversations: (userId?: string) => Promise<void>;
  loadConversation: (sessionId: string) => Promise<void>;
  startNewConversation: () => void;
}

const SESSION_STORAGE_KEY = 'aria_session_id';

export const useChatStore = create<ChatState_Props>((set, get) => {
  // Helper to append streamed content or reasoning to the latest assistant message
  const appendToLastAssistant = (fields: { content?: string; reasoning?: string }) => {
    set((state) => {
      const updated = [...state.messages];
      const lastIndex = updated.length - 1;
      if (lastIndex >= 0 && updated[lastIndex].role === 'assistant') {
        const lastMsg = updated[lastIndex] as any;
        updated[lastIndex] = {
          ...lastMsg,
          content: (lastMsg.content || '') + (fields.content || ''),
          reasoning: (lastMsg.reasoning || '') + (fields.reasoning || ''),
          isCompacting: false,
          lastCompactionStats: null,
        };
      }
      return { messages: updated };
    });
  };

  // Helper to attach tool call info to the latest assistant message
  const addToolCallToLastAssistant = (tool: any) => {
    set((state) => {
      const updated = [...state.messages];
      const lastIndex = updated.length - 1;
      if (lastIndex >= 0 && updated[lastIndex].role === 'assistant') {
        const lastMsg = updated[lastIndex] as any;
        updated[lastIndex] = {
          ...lastMsg,
          toolCalls: [...(lastMsg.toolCalls || []), tool],
        };
      }
      return { messages: updated };
    });
  };

  return {
    sessionId: localStorage.getItem(SESSION_STORAGE_KEY),
    conversations: [],
    messages: [],
    context: {
      segments: [],
      active_count: 0,
      is_expanded: false,
      metrics: {
        total_raw_tokens: 0,
        total_compressed_tokens: 0,
        efficiency_ratio: 1.0,
        warning_level: 'low',
      },
    },
    currentMessageIndex: 0,
    socket: null,
    isConnected: false,
    isStreaming: false,
    awaitingClarification: false,

    connect: () => {
      const existing = get().socket;
      if (
        existing &&
        (existing.readyState === WebSocket.OPEN ||
          existing.readyState === WebSocket.CONNECTING)
      ) {
        return;
      }

      const savedSessionId = get().sessionId;
      const protocol = window.location.protocol === 'https:' ? 'wss:' : 'ws:';
      const query = savedSessionId
        ? `?session_id=${encodeURIComponent(savedSessionId)}`
        : '';
      const ws = new WebSocket(`${protocol}//${window.location.host}/ws${query}`);

      ws.onopen = () => {
        set({ isConnected: true });
        get().fetchConversations();
        if (savedSessionId && get().messages.length === 0) {
          get().loadConversation(savedSessionId);
        }
      };

      ws.onmessage = (event) => {
        const data = JSON.parse(event.data);

        switch (data.type) {
          case 'session_init':
            if (data.session_id) {
              localStorage.setItem(SESSION_STORAGE_KEY, data.session_id);
              set({ sessionId: data.session_id });
            }
            break;

          case 'metadata':
            if (data.session_id && data.session_id !== get().sessionId) {
              localStorage.setItem(SESSION_STORAGE_KEY, data.session_id);
              set({ sessionId: data.session_id });
            }
            set((state) => ({
              context: {
                ...state.context,
                segments: data.context_segments ?? state.context.segments,
                active_count: data.context_segments
                  ? data.context_segments.length
                  : state.context.active_count,
                metrics: data.metrics
                  ? {
                      total_raw_tokens: data.metrics.total_raw,
                      total_compressed_tokens: data.metrics.total_compressed,
                      efficiency_ratio: data.metrics.efficiency,
                      warning_level: data.metrics.warning,
                    }
                  : state.context.metrics,
              },
            }));
            break;

          case 'reasoning_chunk':
            appendToLastAssistant({ reasoning: data.chunk });
            break;

          case 'content_chunk':
            appendToLastAssistant({ content: data.chunk });
            break;

          case 'tool_call':
            addToolCallToLastAssistant(
              data.tool?.function
                ? data.tool
                : {
                    id: data.tool?.id || crypto.randomUUID(),
                    type: 'function',
                    function: {
                      name: data.tool?.name || 'tool',
                      arguments: data.tool?.arguments || '{}',
                    },
                  }
            );
            break;

          case 'tool_result':
            set((state) => {
              const updated = [...state.messages];
              const lastIndex = updated.length - 1;
              if (lastIndex >= 0 && updated[lastIndex].role === 'assistant') {
                const lastMsg = updated[lastIndex] as any;
                const calls = (lastMsg.toolCalls || []).map((tc: any) =>
                  tc.id === data.tool_call_id ? { ...tc, result: data.result } : tc
                );
                updated[lastIndex] = { ...lastMsg, toolCalls: calls };
                // Start a fresh assistant block for the next LLM pass
                updated.push({ role: 'assistant', content: '' } as ChatMessage);
              }
              return { messages: updated };
            });
            break;

          case 'status_update':
            // Update status without splitting the active assistant message
            set((state) => {
              const updated = [...state.messages];
              const lastIndex = updated.length - 1;
              if (lastIndex >= 0 && updated[lastIndex].role === 'assistant') {
                updated[lastIndex] = {
                  ...updated[lastIndex],
                  statusText: data.content,
                } as any;
              }
              return { messages: updated };
            });
            break;

          case 'ask_user':
            set((state) => ({
              isStreaming: false,
              awaitingClarification: true,
              messages: [
                ...state.messages,
                { role: 'assistant', content: data.content } as ChatMessage,
              ],
            }));
            break;

          case 'context_compacted':
            set({
              isCompacting: false,
              lastCompactionStats: data.skipped
                ? null
                : {
                    strategy: data.strategy,
                    before_tokens: data.before_tokens,
                    after_tokens: data.after_tokens,
                    tokens_saved: data.tokens_saved,
                  },
            });
            break;

          case 'done':
          case 'interrupted': 
            set({ isStreaming: false, awaitingClarification: false });
            // Refresh sidebar list so updated last_turn_at / auto-title appears
            get().fetchConversations();
            break;

          case 'error':
            set({ isStreaming: false, awaitingClarification: false });
            break;
        }
      };

      ws.onclose = () => {
        set({
          isConnected: false,
          isStreaming: false,
          awaitingClarification: false,
          socket: null,
        });
      };

      ws.onerror = (err) => {
        console.error('WebSocket error:', err);
        set({ isStreaming: false, awaitingClarification: false });
      };

      set({ socket: ws });
    },

    sendMessage: (prompt: string, modelName: string) => {
      const ws = get().socket;
      if (!ws || ws.readyState !== WebSocket.OPEN) {
        console.warn('WebSocket is not connected');
        return;
      }

      const activeSessionId = get().sessionId;

      set((state) => ({
        isStreaming: true,
        awaitingClarification: false,
        messages: [
          ...state.messages,
          { role: 'user', content: prompt } as ChatMessage,
          { role: 'assistant', content: '' } as ChatMessage,
        ],
      }));

      ws.send(
        JSON.stringify({
          session_id: activeSessionId,
          prompt,
          model_name: modelName,
        })
      );
    },

    cancelGeneration: () => {
      const ws = get().socket;
      if (ws && ws.readyState === WebSocket.OPEN) {
        ws.send(JSON.stringify({ type: 'cancel' }));
      }
    },

    fetchConversations: async (userId = 'zakk') => {
      try {
        const res = await fetch(`/api/conversations?user_id=${encodeURIComponent(userId)}`);
        if (!res.ok) return;
        const data: ConversationSummary[] = await res.json();
        set({ conversations: data });
      } catch (err) {
        console.error('Failed to fetch conversations:', err);
      }
    },

    loadConversation: async (sessionId: string) => {
      try {
        const res = await fetch(`/api/conversations/${encodeURIComponent(sessionId)}`);
        if (!res.ok) return;
        const data = await res.json();

        const turns = data.turns || [];

        let restoredCompactionStats = null;
        for (let i = turns.length - 1; i >= 0; i--) {
          const t = turns[i];
          if (t.role === 'system' && t.content?.includes('"event": "context_compaction"')) {
            try {
              const parsed = JSON.parse(t.content);
              restoredCompactionStats = {
                strategy: parsed.strategy,
                before_tokens: parsed.before_tokens,
                after_tokens: parsed.after_tokens,
                tokens_saved: parsed.before_tokens - parsed.after_tokens,
              };
              break;
            } catch {
              // ignore malformed JSON
            }
          }
        }

        const loadedMessages: ChatMessage[] = turns
          .filter((t: any) => t.role === 'user' || t.role === 'assistant')
          .map((t: any) => ({
            role: t.role,
            content: t.content || '',
            reasoning: t.reasoning || undefined,
            toolCalls: t.tool_calls || undefined,
          }));

        localStorage.setItem(SESSION_STORAGE_KEY, sessionId);
        set({
          sessionId,
          messages: loadedMessages,
          lastCompactionStats: restoredCompactionStats,
          isStreaming: false,
          awaitingClarification: false,
        });

        const ws = get().socket;
        if (ws && ws.readyState === WebSocket.OPEN) {
          ws.send(JSON.stringify({ type: 'switch_session', session_id: sessionId }));
        }
      } catch (err) {
        console.error('Failed to load conversation:', err);
      }
    },

    startNewConversation: () => {
      const newSessionId = crypto.randomUUID();
      localStorage.setItem(SESSION_STORAGE_KEY, newSessionId);
      set({
        sessionId: newSessionId,
        messages: [],
        isStreaming: false,
        awaitingClarification: false,
      });
    },

    addMessage: (message) =>
      set((state) => ({
        messages: [...state.messages, message],
      })),

    setContext: (context) => set({ context }),

    toggleContextExpansion: () =>
      set((state) => ({
        context: { ...state.context, is_expanded: !state.context.is_expanded },
      })),

    compactContext: (modelName?: string) => {
    const ws = get().socket;
    if (!ws || ws.readyState !== WebSocket.OPEN) {
      console.warn('WebSocket is not connected');
      return;
    }
    set({ isCompacting: true });
    ws.send(
      JSON.stringify({
        type: 'compact',
        session_id: get().sessionId,
        model_name: modelName,
      })
    );
  },
  };
});
