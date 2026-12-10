import React, { useState, useEffect, useRef } from 'react';
import { useChatStore } from '../../store/useChatStore';
import { ChatMessage, ToolCall } from '../../types/index';

// 1. Collapsible Reasoning / Thinking Accordion
const ReasoningBlock: React.FC<{ reasoning: string; isStreaming?: boolean }> = ({
  reasoning,
  isStreaming,
}) => {
  const [isOpen, setIsOpen] = useState(false);

  if (!reasoning) return null;

  return (
    <div className="mb-2 rounded-lg border border-gray-700 bg-gray-950/80 text-xs">
      <button
        type="button"
        onClick={() => setIsOpen(!isOpen)}
        className="flex w-full items-center justify-between px-3 py-1.5 text-left text-gray-400 hover:text-gray-200"
      >
        <span className="flex items-center gap-2 font-medium">
          <span
            className={`inline-block h-2 w-2 rounded-full bg-purple-500 ${
              isStreaming ? 'animate-pulse' : ''
            }`}
          />
          {isStreaming ? 'Thinking...' : 'Thought Process'}
        </span>
        <span>{isOpen ? '▲' : '▼'}</span>
      </button>

      {isOpen && (
        <div className="border-t border-gray-800 px-3 py-2 font-mono text-gray-400 whitespace-pre-wrap leading-relaxed">
          {reasoning}
        </div>
      )}
    </div>
  );
};

// 2. Expandable Tool-Call Badge
const ToolCallBadge: React.FC<{ tool: ToolCall }> = ({ tool }) => {
  const [expanded, setExpanded] = useState(false);

  return (
    <div className="mb-2 inline-block w-full rounded-md border border-blue-900/60 bg-blue-950/40 text-xs">
      <button
        type="button"
        onClick={() => setExpanded(!expanded)}
        className="flex w-full items-center justify-between px-2.5 py-1.5 text-blue-300 hover:text-blue-100"
      >
        <span className="flex items-center gap-1.5 font-mono">
          <span>⚙️</span>
          <span className="font-semibold">{tool.name}</span>
        </span>
        <span className="text-[10px] text-blue-400">
          {expanded ? 'Hide args' : 'View args'}
        </span>
      </button>

      {expanded && (
        <pre className="overflow-x-auto border-t border-blue-900/40 px-2.5 py-2 font-mono text-[11px] text-blue-200">
          {tool.arguments || '{}'}
        </pre>
      )}
    </div>
  );
};

export const ChatWindow: React.FC = () => {
  const [input, setInput] = useState('');
  const [selectedModel, setSelectedModel] = useState('');
  const bottomRef = useRef<HTMLDivElement | null>(null);

  const messages = useChatStore((state) => state.messages);
  const sendMessage = useChatStore((state) => state.sendMessage);
  const isConnected = useChatStore((state) => state.isConnected);
  const isStreaming = useChatStore((state) => state.isStreaming);
  const awaitingClarification = useChatStore((state) => state.awaitingClarification);

  // Fetch models on mount
  useEffect(() => {
    fetch('http://localhost:8001/models')
      .then((res) => res.json())
      .then((data) => {
        if (data && data.length > 0) {
          setSelectedModel(data[0].name);
        }
      })
      .catch((err) => console.error('Failed to fetch models:', err));
  }, []);

  // Auto-scroll as chunks and status updates stream in
  useEffect(() => {
    bottomRef.current?.scrollIntoView({ behavior: 'smooth' });
  }, [messages]);

  const handleSend = () => {
    if (!input.trim() || !isConnected || isStreaming) return;
    sendMessage(input, selectedModel);
    setInput('');
  };

  return (
    <div className="flex flex-col h-full bg-gray-900 text-white">
      <div className="flex-1 overflow-y-auto p-4">
        {messages.map((m: ChatMessage, i: number) => {
          const isLast = i === messages.length - 1;
          const isUser = m.role === 'user';

          // Proactive background status updates ("Almost done...")
          if (m.isProactive) {
            return (
              <div key={i} className="my-2 flex justify-center">
                <span className="rounded-full border border-amber-800/50 bg-amber-950/30 px-3 py-1 text-xs text-amber-300">
                  ⏳ {m.content}
                </span>
              </div>
            );
          }

          // Hide empty assistant placeholder until reasoning, tool calls, or content arrive
          if (!isUser && !m.content && !m.reasoning && (!m.toolCalls || m.toolCalls.length === 0)) {
            return null;
          }

          return (
            <div
              key={i}
              className={`mb-4 flex ${isUser ? 'justify-end' : 'justify-start'}`}
            >
              <div
                className={`max-w-[80%] rounded-lg p-3 text-sm ${
                  isUser ? 'bg-blue-900 text-white' : 'bg-gray-800 text-gray-100'
                }`}
              >
                {/* Collapsible Reasoning */}
                {!isUser && m.reasoning && (
                  <ReasoningBlock
                    reasoning={m.reasoning}
                    isStreaming={isStreaming && isLast && !m.content}
                  />
                )}

                {/* Tool-Call Badges */}
                {!isUser && m.toolCalls && m.toolCalls.length > 0 && (
                  <div className="mb-2 space-y-1">
                    {m.toolCalls.map((tool, tIdx) => (
                      <ToolCallBadge key={tool.id || tIdx} tool={tool} />
                    ))}
                  </div>
                )}

                {/* Message Text */}
                <div className="whitespace-pre-wrap leading-relaxed">{m.content}</div>
              </div>
            </div>
          );
        })}
        <div ref={bottomRef} />
      </div>

      <div className="p-4 border-t border-gray-800 flex gap-4">
        <input
          className={`flex-1 bg-gray-800 p-2 rounded outline-none border ${
            awaitingClarification ? 'border-amber-500' : 'border-transparent'
          }`}
          placeholder={
            awaitingClarification
              ? 'Reply to clarify so the AI can continue...'
              : 'Type a message...'
          }
          value={input}
          onChange={(e) => setInput(e.target.value)}
          onKeyDown={(e) => e.key === 'Enter' && handleSend()}
        />
        <button
          onClick={handleSend}
          disabled={!input.trim() || !isConnected || isStreaming}
          className="bg-blue-600 hover:bg-blue-500 disabled:opacity-50 px-4 py-2 rounded font-medium"
        >
          Send
        </button>
      </div>
    </div>
  );
};
