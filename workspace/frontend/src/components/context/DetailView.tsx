import React from 'react';
import { ContextSegment } from '../types';

interface DetailViewProps {
    segments: ContextSegment[];
}

export const DetailView: React.FC<DetailViewProps> = ({ segments }) => {
    return (
        <div className="p-6 bg-black/40">
            <h2 className="text-xl font-bold mb-4 border-b border-gray-800 pb-2">DETAILED_CONTEXT_ANALYSIS</h2>
            <div className="grid grid-cols-1 gap-4">
                {segments.map((seg, idx) => (
                    <div key={idx} className="p-4 border border-gray-800 rounded bg-gray-900/40">
                        <div className="flex justify-between mb-2">
                            <span className="px-2 py-0.5 rounded bg-blue-900/50 text-blue-300 text-xs">
                                {seg.level.toUpperCase()}
                            </span>
                            <span className="text-gray-600 text-xs">INDEX: {seg.original_index}</span>
                        </div>
                        <p className="text-sm text-gray-300 whitespace-pre-wrap">
                            {seg.content}
                        </p>
                        <div className="mt-2">
                            <div className="h-1 w-full bg-gray-800">
                                <div 
                                    className={`h-full ${seg.level === 'raw' ? 'bg-green-500' : 'bg-blue-500'}`} 
                                    style={{width: '100%'}}
                                />
                            </div>
                        </div>
                    </div>
                ))}
            </div>
        </div>
    );
};
