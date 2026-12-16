using NativeWebSocket;
using System;
using System.Text;
using UnityEngine;

public class AriaWebSocketClient : MonoBehaviour
{

    [Header("ARIA Backend Settings")]
    [SerializeField] private string host = "localhost";
    [SerializeField] private int port = 8001;
    [SerializeField] private string wsRoute = "/ws"; // Update to match workspace/backend/main.py
    [SerializeField] private string modelName = ""; // Leave empty to use settings.instances[0].name
    [SerializeField] private AriaEventRouter eventRouter;

    private NativeWebSocket.WebSocket _ws;

    async void Start()
    {
        string serverUrl = $"ws://{host}:{port}{wsRoute}";
        _ws = new WebSocket(serverUrl);

        _ws.OnOpen += () =>
        {
            eventRouter?.NotifySocketConnected();
            Debug.Log($"[ARIA] Connected to backend at {serverUrl}");
        };

        _ws.OnMessage += (bytes) =>
        {
            string message = Encoding.UTF8.GetString(bytes);
            // Only log non-streaming lifecycle/tool events so base64 audio & token ticks don't flood the Console
            if (!message.Contains("\"audio_chunk\"") &&
                !message.Contains("\"content_chunk\"") &&
                !message.Contains("\"reasoning_chunk\"") &&
                !message.Contains("\"context_metadata\"") &&
                !message.Contains("\"timings\""))
            {
                Debug.Log($"[ARIA WS] {message}");
            }
            //Debug.Log($"[ARIA Stream] {message}");
            // Dispatch incoming JSON events to your Unity HUD here
            eventRouter?.OnRawJsonReceived(message);
        };

        _ws.OnError += (errorMsg) =>
        {
            Debug.LogError($"[ARIA] WebSocket Error: {errorMsg}");
        };

        _ws.OnClose += async (closeCode) =>
        {
            Debug.LogWarning($"[ARIA] Connection closed ({closeCode})");
            if (eventRouter != null) eventRouter.NotifySocketClosed();

            if (Application.isPlaying && closeCode != NativeWebSocket.WebSocketCloseCode.Normal)
            {
                await System.Threading.Tasks.Task.Delay(2000);
                if (Application.isPlaying && _ws != null)
                {
                    await _ws.Connect();
                }
            }
        };

        await _ws.Connect();
    }

    void Update()
    {
#if !UNITY_WEBGL || UNITY_EDITOR
        _ws?.DispatchMessageQueue();
#endif
    }

    public async void SendMessageToAria(string userPrompt)
    {
        if (_ws != null && _ws.State == NativeWebSocket.WebSocketState.Open)
        {
            string escapedPrompt = EscapeJson(userPrompt);
            string payload;

            if (string.IsNullOrWhiteSpace(modelName))
            {
                payload = $"{{\"prompt\":\"{escapedPrompt}\"}}";
            }
            else
            {
                string escapedModel = EscapeJson(modelName);
                payload = $"{{\"prompt\":\"{escapedPrompt}\",\"model_name\":\"{escapedModel}\"}}";
            }

            await _ws.SendText(payload);
        }
    }

    public async void SendCancelToAria()
    {
        if (_ws != null && _ws.State == NativeWebSocket.WebSocketState.Open)
        {
            await _ws.SendText("{\"type\":\"cancel\"}");
        }
    }

    public async void SendEndReasoningToAria()
    {
        if (_ws != null && _ws.State == NativeWebSocket.WebSocketState.Open)
        {
            await _ws.SendText("{\"type\":\"end_reasoning\"}");
        }
    }

    private string EscapeJson(string s)
    {
        return s.Replace("\\", "\\\\")
                .Replace("\"", "\\\"")
                .Replace("\n", "\\n")
                .Replace("\r", "\\r")
                .Replace("\t", "\\t");
    }

    private async void OnApplicationQuit()
    {
        if (_ws != null)
        {
            await _ws.Close();
        }
    }

    public async void SendRawJson(string json)
    {
        if (_ws == null)
        {
            Debug.LogWarning("[ARIA] SendRawJson dropped: _ws is null (check for duplicate ARIAWebSocketClient in scene).");
            return;
        }
        if (_ws.State != NativeWebSocket.WebSocketState.Open)
        {
            Debug.LogWarning($"[ARIA] SendRawJson dropped: _ws.State is {_ws.State}");
            return;
        }
        await _ws.SendText(json);
    }
}
