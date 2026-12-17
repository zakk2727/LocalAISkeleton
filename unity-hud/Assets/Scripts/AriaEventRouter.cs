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
    public bool _isReasoning = false;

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

    public void OnRawJsonReceived(string json)
    {
        _incomingQueue.Enqueue(json);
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
