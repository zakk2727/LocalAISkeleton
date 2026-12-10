import React, { useEffect, useState } from 'react';
import { useChatStore } from '../../store/useChatStore';

interface ContextSidebarProps {
    className?: string;
}

export const ContextSidebar: React.FC<ContextSidebarProps> = ({ className }) => {
    const {
        context,
        toggleContextExpansion,
        sessionId,
        conversations,
        fetchConversations,
        loadConversation,
        startNewConversation,
        isCompacting,
        lastCompactionStats,
        compactContext,
    } = useChatStore();

    const [activeTab, setActiveTab] = useState<'sessions' | 'context'>('sessions');
    const isExpanded = context.is_expanded;

    useEffect(() => {
        fetchConversations();
    }, [fetchConversations]);

    const getWarningColor = (level: string) => {
        switch (level) {
            case 'high':
                return 'text-red-500';
            case 'medium':
                return 'text-yellow-500';
            default:
                return 'text-green-500';
        }
    };

    const formatTimestamp = (isoString: string | null) => {
        if (!isoString) return '';
        const date = new Date(isoString);
        return date.toLocaleString(undefined, {
            month: 'short',
            day: 'numeric',
            hour: '2-digit',
            minute: '2-digit',
        });
    };

        return (
        <div className={`h-full flex flex-col border-l border-gray-800 bg-gray-900/50 ${className}`}>
            {/* Header & Tab Switcher */}
            <div className="p-4 border-b border-gray-800 flex justify-between items-center gap-2">
                <div className="flex items-center gap-2">
                    <button
                        onClick={() => setActiveTab('sessions')}
                        className={`text-xs font-bold px-2 py-1 rounded transition ${
                            activeTab === 'sessions'
                                ? 'bg-blue-900/60 text-blue-300 border border-blue-700/60'
                                : 'text-gray-400 hover:bg-gray-800'
                        }`}
                    >
                        SESSIONS ({conversations.length})
                    </button>
                    <button
                        onClick={() => setActiveTab('context')}
                        className={`text-xs font-bold px-2 py-1 rounded transition ${
                            activeTab === 'context'
                                ? 'bg-blue-900/60 text-blue-300 border border-blue-700/60'
                                : 'text-gray-400 hover:bg-gray-800'
                        }`}
                    >
                        CONTEXT_VIEW
                    </button>
                </div>

                {activeTab === 'sessions' ? (
                    <button
                        onClick={startNewConversation}
                        className="text-xs font-bold px-2 py-1 rounded bg-green-900/40 text-green-300 border border-green-800/60 hover:bg-green-900/70 transition"
                    >
                        + NEW
                    </button>
                ) : (
                    <div className="flex items-center gap-1.5">
                        <button
                            onClick={() => compactContext()}
                            disabled={isCompacting}
                            className={`text-xs font-bold px-2 py-1 rounded border transition ${
                                isCompacting
                                    ? 'border-yellow-800/60 bg-yellow-950/40 text-yellow-400 cursor-wait'
                                    : 'border-purple-800/60 bg-purple-950/40 text-purple-300 hover:bg-purple-900/60'
                            }`}
                        >
                            {isCompacting ? 'COMPACTING...' : 'COMPACT NOW'}
                        </button>
                        <button
                            onClick={toggleContextExpansion}
                            className="text-xs text-gray-300 p-1 hover:bg-gray-800 rounded"
                        >
                            {isExpanded ? 'MINIMIZE' : 'EXPAND'}
                        </button>
                    </div>
                )}
            </div>

            {/* Body */}
            <div className="flex-1 overflow-y-auto">
                {activeTab === 'sessions' ? (
                    <div className="p-3 space-y-2">
                        {conversations.length === 0 ? (
                            <p className="text-xs text-gray-500 text-center py-6">
                                NO_SAVED_SESSIONS
                            </p>
                        ) : (
                            conversations.map((conv) => {
                                const isActive = conv.session_id === sessionId;
                                return (
                                    <button
                                        key={conv.session_id}
                                        onClick={() => loadConversation(conv.session_id)}
                                        className={`w-full text-left p-2.5 rounded border transition ${
                                            isActive
                                                ? 'border-blue-500/70 bg-blue-950/40'
                                                : 'border-gray-800 bg-gray-900/40 hover:bg-gray-800/60'
                                        }`}
                                    >
                                        <div className="flex justify-between items-center mb-1">
                                            <span className="text-[10px] uppercase tracking-wider text-gray-500">
                                                {conv.source || 'aria-ui'}
                                            </span>
                                            <span className="text-[10px] text-gray-500">
                                                {formatTimestamp(conv.last_turn_at || conv.started_at)}
                                            </span>
                                        </div>
                                        <p className="text-xs text-gray-200 font-medium truncate">
                                            {conv.name || 'Untitled Session'}
                                        </p>
                                    </button>
                                );
                            })
                        )}
                    </div>
                ) : isExpanded ? (
                    <div className="p-4">
                        {lastCompactionStats && (
                            <div className="mb-3 px-2.5 py-1.5 rounded border border-purple-800/50 bg-purple-950/30 flex justify-between items-center text-[11px] text-purple-300">
                                <span>COMPACTED ({lastCompactionStats.strategy})</span>
                                <span>
                                    {lastCompactionStats.before_tokens} → {lastCompactionStats.after_tokens} (-{lastCompactionStats.tokens_saved})
                                </span>
                            </div>
                        )}

                        <div className="flex justify-between mb-4">
                            <span className="text-xs text-gray-500">
                                TOTAL_RAW: {context.metrics.total_raw_tokens}
                            </span>
                            <span className="text-xs text-gray-500">
                                EFFICIENCY: {(context.metrics.efficiency_ratio * 100).toFixed(1)}%
                            </span>
                            <span
                                className={`text-xs font-bold ${getWarningColor(
                                    context.metrics.warning_level
                                )}`}
                            >
                                {context.metrics.warning_level.toUpperCase()}
                            </span>
                        </div>
                        <div className="grid grid-cols-1 gap-4">
                            {context.segments.map((seg, idx) => (
                                <div
                                    key={idx}
                                    className="p-4 border border-gray-800 rounded bg-gray-900/40"
                                >
                                    <div className="flex justify-between mb-2">
                                        <span className="px-2 py-0.5 rounded bg-blue-900/50 text-blue-300 text-xs">
                                            {seg.level}
                                        </span>
                                        <span className="text-gray-600 text-xs">
                                            {seg.token_count} → {seg.compressed_count}
                                        </span>
                                    </div>
                                    <p className="text-sm text-gray-300 whitespace-pre-wrap">
                                        {seg.content}
                                    </p>
                                </div>
                            ))}
                        </div>
                    </div>
                ) : (
                    <div className="p-4">
                        {lastCompactionStats && (
                            <div className="mb-3 px-2.5 py-1.5 rounded border border-purple-800/50 bg-purple-950/30 flex justify-between items-center text-[11px] text-purple-300">
                                <span>COMPACTED ({lastCompactionStats.strategy})</span>
                                <span>
                                    {lastCompactionStats.before_tokens} → {lastCompactionStats.after_tokens} (-{lastCompactionStats.tokens_saved})
                                </span>
                            </div>
                        )}
                        
                        <div className="flex justify-between mb-4">
                            <span className="text-xs text-gray-500">
                                TOTAL_RAW: {context.metrics.total_raw_tokens}
                            </span>
                            <span className="text-xs text-gray-500">
                                EFFICIENCY: {(context.metrics.efficiency_ratio * 100).toFixed(1)}%
                            </span>
                            <span
                                className={`text-xs font-bold ${getWarningColor(
                                    context.metrics.warning_level
                                )}`}
                            >
                                {context.metrics.warning_level.toUpperCase()}
                            </span>
                        </div>
                        <div className="space-y-2">
                            {context.segments.map((seg, idx) => (
                                <div
                                    key={idx}
                                    className={`p-2 rounded text-xs border ${
                                        seg.level === 'raw'
                                            ? 'border-green-900/50'
                                            : 'border-blue-900/50'
                                    }`}
                                >
                                    <div className="flex justify-between mb-1">
                                        <span className="text-[10px] opacity-50">
                                            {seg.level.toUpperCase()}
                                        </span>
                                        <span className="text-[10px] opacity-50">
                                            {seg.token_count} → {seg.compressed_count}
                                        </span>
                                    </div>
                                    <p className="text-gray-300">
                                        {seg.content.substring(0, 100)}
                                        {seg.content.length > 100 ? '...' : ''}
                                    </p>
                                </div>
                            ))}
                        </div>
                    </div>
                )}
            </div>
        </div>
    );
};
