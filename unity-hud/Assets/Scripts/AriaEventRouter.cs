using System;
using System.Collections.Concurrent;
using TMPro;
using UnityEngine;

[Serializable]
public class AriaMetrics
{
    public int total_raw;
    public int total_compressed;
    public float efficiency;
    public string warning;
}

[Serializable]
public class AriaToolCall
{
    public string id;
    public string name;
    public string arguments;
}

[Serializable]
public class AriaPacket
{
    public string type;
    public string session_id;
    public string chunk;
    public string content;
    public string name;
    public AriaToolCall tool;
    public AriaMetrics metrics;
}

public class AriaEventRouter : MonoBehaviour
{
    [Header("HUD References")]
    [SerializeField] private AriaWebSocketClient wsClient;
    [SerializeField] private TMP_Text responseDisplay;
    [SerializeField] private TMP_Text statusBadge;
    [SerializeField] private TMP_InputField promptInput;
    [SerializeField] private TMP_Text contextTelemetryText;
    [SerializeField] private AriaCoreVisualizer coreVisualizer;
    public ARIA.HUD.AriaHudFeatureManager featureManager;

    private readonly ConcurrentQueue<string> _incomingQueue = new ConcurrentQueue<string>();
    private bool _isReasoning = false;

    private void Start()
    {
        if (statusBadge != null)
            statusBadge.text = "CONNECTING // LINKING...";

        if (featureManager != null)
            featureManager.SetConnectedState(false);

        if (promptInput != null)
        {
            promptInput.onSubmit.AddListener(HandleUserSubmit);
            promptInput.Select();
            promptInput.ActivateInputField();
        }
    }

    private void Update()
    {
        // Drain all WebSocket messages safely on Unity's main thread
        while (_incomingQueue.TryDequeue(out string rawJson))
        {
            if (rawJson.Contains("\"_ws_open\""))
            {
                if (statusBadge != null) statusBadge.text = "ONLINE // READY";
                if (featureManager != null) featureManager.SetConnectedState(true);
                continue;
            }
            if (rawJson.Contains("\"_ws_closed\""))
            {
                if (statusBadge != null) statusBadge.text = "OFFLINE // DISCONNECTED";
                if (featureManager != null) featureManager.SetConnectedState(false);
                continue;
            }

            // Skip forwarding subagent telemetry to featureManager if it doesn't expect those event types
            if (rawJson.Contains("\"subagent_update\"") || rawJson.Contains("\"subagent_sync\""))
            {
                continue;
            }

            if (featureManager != null)
            {
                featureManager.HandleBackendEvent(rawJson);
            }
        }
    }

    public void HandleUserSubmit(string text)
    {
        if (string.IsNullOrWhiteSpace(text)) return;

        _isReasoning = false;

        if (responseDisplay != null)
        {
            responseDisplay.text += $"\n\n<color=#00F0FF><b>YOU:</b></color> {text}\n<color=#A855F7><b>ARIA:</b></color> ";
        }

        if (statusBadge != null) statusBadge.text = "PROCESSING...";
        coreVisualizer?.SetState(AriaCoreVisualizer.AriaState.Thinking);

        //wsClient?.SendMessageToAria(text);

        if (featureManager != null)
        {
            featureManager.SubmitPrompt(text);
        }

        if (promptInput != null)
        {
            promptInput.text = "";
            promptInput.ActivateInputField();
        }
    }

    // Called from AriaWebSocketClient._ws.OnMessage (any thread)
    public void OnRawJsonReceived(string json)
    {
        _incomingQueue.Enqueue(json);
    }

    private void ProcessJsonOnMainThread(string json)
    {
        try
        {
            AriaPacket packet = JsonUtility.FromJson<AriaPacket>(json);

            switch (packet.type)
            {
                case "reasoning_chunk":
                    if (!_isReasoning)
                    {
                        _isReasoning = true;
                        if (statusBadge != null) statusBadge.text = "REASONING...";
                        if (responseDisplay != null) responseDisplay.text += "\n<color=#64748B><i>[Thinking] ";
                    }
                    if (responseDisplay != null) responseDisplay.text += packet.chunk;
                    break;

                case "content_chunk":
                    if (_isReasoning)
                    {
                        _isReasoning = false;
                        if (responseDisplay != null) responseDisplay.text += "</i></color>\n";
                    }
                    if (statusBadge != null) statusBadge.text = "STREAMING...";
                    if (responseDisplay != null) responseDisplay.text += packet.chunk;
                    break;

                case "tool_call":
                    string toolName = packet.tool != null ? packet.tool.name : "TOOL";
                    if (statusBadge != null) statusBadge.text = $"TOOL: {toolName.ToUpper()}";
                    coreVisualizer?.SetState(AriaCoreVisualizer.AriaState.ToolExecution);
                    break;

                case "status_update":
                    if (statusBadge != null) statusBadge.text = packet.content.ToUpper();
                    break;

                case "ask_user":
                    if (statusBadge != null) statusBadge.text = "AWAITING CLARIFICATION";
                    if (responseDisplay != null) responseDisplay.text += $"\n<color=#F59E0B><b>[ARIA QUERY]:</b></color> {packet.content}\n";
                    coreVisualizer?.SetState(AriaCoreVisualizer.AriaState.Idle);
                    break;

                case "metadata":
                    if (packet.metrics != null && contextTelemetryText != null)
                    {
                        float savedPct = (1f - packet.metrics.efficiency) * 100f;
                        contextTelemetryText.text = $"CTX: {packet.metrics.total_compressed}/{packet.metrics.total_raw} TOKENS ({savedPct:F0}% COMP)";
                    }
                    break;

                case "subagent_update":
                case "subagent_sync":
                    break;

                default:
                    if (statusBadge != null) statusBadge.text = "ONLINE // READY";
                    coreVisualizer?.SetState(AriaCoreVisualizer.AriaState.Idle);
                    break;
            }
        }
        catch (Exception e)
        {
            Debug.LogWarning($"[ARIA JSON Parse] {e.Message} | Raw: {json}");
        }
    }

    public void NotifySocketConnected()
    {
        _incomingQueue.Enqueue("{\"type\":\"_ws_open\"}");
    }

    public void NotifySocketClosed()
    {
        _incomingQueue.Enqueue("{\"type\":\"_ws_closed\"}");
    }

}
