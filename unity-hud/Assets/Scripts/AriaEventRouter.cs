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

    // File Sync / Live Editor fields
    public string path;
    public string mode;
    public string old_string;
    public string new_string;
    public string @event;
    public bool is_dir;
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
    public ARIA.HUD.AriaFileEditorController fileEditorController;

    private readonly ConcurrentQueue<string> _incomingQueue = new ConcurrentQueue<string>();
    public bool _isReasoning = false;

    private void Start()
    {
        if (fileEditorController == null)
            fileEditorController = FindAnyObjectByType<ARIA.HUD.AriaFileEditorController>();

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

            if (TryRouteFileSyncEvent(rawJson))
            {
                continue;
            }

            if (featureManager != null)
            {
                featureManager.HandleBackendEvent(rawJson);
            }
        }
    }

    private bool TryRouteFileSyncEvent(string rawJson)
    {
        if (!rawJson.Contains("\"file_stream_") && !rawJson.Contains("\"fs_disk_event\""))
            return false;

        if (fileEditorController == null)
            fileEditorController = FindAnyObjectByType<ARIA.HUD.AriaFileEditorController>();

        if (fileEditorController == null)
            return true;

        try
        {
            AriaPacket pkt = JsonUtility.FromJson<AriaPacket>(rawJson);
            if (pkt == null || string.IsNullOrEmpty(pkt.type))
                return false;

            switch (pkt.type)
            {
                case "file_stream_start":
                    fileEditorController.OnFileStreamStart(
                        pkt.path,
                        pkt.mode,
                        pkt.content,
                        pkt.old_string,
                        pkt.new_string
                    );
                    return true;

                case "file_stream_chunk":
                    fileEditorController.OnFileStreamChunk(pkt.path, pkt.chunk);
                    return true;

                case "file_stream_end":
                    fileEditorController.OnFileStreamEnd(pkt.path);
                    return true;

                case "fs_disk_event":
                    fileEditorController.OnDiskWatcherEvent(pkt.@event, pkt.path, pkt.is_dir);
                    return true;
            }
        }
        catch (Exception ex)
        {
            Debug.LogWarning($"[AriaEventRouter] Failed to parse file sync event: {ex.Message}");
        }

        return false;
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
