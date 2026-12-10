import React from 'react';
import { ChatWindow } from './components/chat/ChatWindow';
import { ContextSidebar } from './components/context/ContextSidebar';
import { useChatStore } from './store/useChatStore';

const App: React.FC = () => {
    React.useEffect(() => {
        useChatStore.getState().connect();
    }, []);

    return (
        <div className="flex h-screen w-full bg-black">
            <div className="flex-1 border-r border-gray-800">
                <ChatWindow />
            </div>
            <div className="w-80 md:w-96">
                <ContextSidebar />
            </div>
        </div>
    );
};

export default App;
