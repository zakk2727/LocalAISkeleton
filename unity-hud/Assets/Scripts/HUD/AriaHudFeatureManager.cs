using System;
using System.Collections;
using System.Collections.Generic;
using System.Text;
using TMPro;
using UnityEngine;
using UnityEngine.InputSystem;
using UnityEngine.Networking;
using UnityEngine.UI;


namespace ARIA.HUD
{
    public class AriaHudFeatureManager : MonoBehaviour
    {
        #region HEADERS

        [Header("Connection Lockout")]
        public CanvasGroup interactiveHudGroup;

        [Header("Backend Endpoints")]
        public string httpBaseUrl = "http://localhost:8001";
        public string userId = "zakk";

        [Header("Core References")]
        public AriaWebSocketClient wsClient;
        public AriaOrbitalRings orbitalRings;
        public TMP_InputField promptInput;
        public TextMeshProUGUI statusBadgeText;
        public AriaVoicePlayer voicePlayer;

        [Header("UI Containers (Populated by Builder)")]
        public TMP_Dropdown modelDropdown;
        public RectTransform sessionsListContent;
        public RectTransform chatTranscriptContent;
        public ScrollRect chatScrollRect;
        public TextMeshProUGUI telemetrySummaryText;
        public RectTransform segmentsListContent;
        public Button compactButton;
        public Button stopButton;
        public TextMeshProUGUI muteButtonLabel;
        public List<HudCollapsiblePanel> allPanels = new List<HudCollapsiblePanel>();
        public List<HudDockableWindow> allDockableWindows = new List<HudDockableWindow>();

        [Header("Sub-Agent Containers (Populated by Builder)")]
        public RectTransform subAgentsListContent;
        public GameObject subAgentTraceDrawer;
        public TextMeshProUGUI subAgentTraceHeader;
        public TextMeshProUGUI subAgentTraceBody;
        public Button subAgentTraceCloseBtn;
        public Func<Transform, SubAgentNodeView> onCreateWorkerCard;

        [Header("Attachments")]
        [SerializeField] private AriaAttachmentUploader attachmentUploader;

        [Header("Robinhood Agent Trading")]
        [SerializeField] private AriaTradingSimController tradingSim;

        #endregion

        #region OTHER VARIABLES AND CLASSES

        public string ActiveSessionId { get; private set; }
        public string SelectedModelName
        {
            get
            {
                if (modelDropdown != null && modelDropdown.options.Count > 0)
                    return modelDropdown.options[modelDropdown.value].text;
                return "ARIA-27B-Multimodal";
            }
        }

        private bool _zenMode;
        private bool _awaitingClarification;
        private AssistantTurnBlock _activeTurnBlock;
        private bool _startNewPassBlock;
        private readonly List<string> _availableModels = new List<string>();

        private readonly Dictionary<string, SubAgentNodeView> _activeWorkerCards = new Dictionary<string, SubAgentNodeView>();
        private string _inspectedTaskId;
        private Coroutine _tracePollCoroutine;
        private string _lastSyncedSessionId;

        public TextMeshProUGUI micButtonLabel;
        public AriaVoiceRecorder voiceRecorder;
        public TextMeshProUGUI reasoningEffortLabel;

        private static readonly string[] ReasoningEffortTiers = { "", "none", "low", "medium", "high", "xhigh" };
        private int _reasoningEffortIndex = 0;
        public string SelectedReasoningEffort => ReasoningEffortTiers[_reasoningEffortIndex];
        
        private class AssistantTurnBlock
        {
            public GameObject root;
            public Button reasoningToggleBtn;
            public TextMeshProUGUI reasoningHeaderText;
            public TextMeshProUGUI reasoningBodyText;
            public bool reasoningExpanded;
            public StringBuilder reasoningBuffer = new StringBuilder();

            public Button toolsToggleBtn;
            public TextMeshProUGUI toolsHeaderText;
            public TextMeshProUGUI toolsBodyText;
            public bool toolsExpanded;
            public int toolCount;
            public StringBuilder toolsBuffer = new StringBuilder();

            public TextMeshProUGUI contentText;
            public StringBuilder contentBuffer = new StringBuilder();
        }

        #endregion

        private void Start()
        {
            if (attachmentUploader == null)
                attachmentUploader = GetComponent<AriaAttachmentUploader>();

            if (tradingSim == null)
                tradingSim = GetComponent<AriaTradingSimController>();

            if (subAgentTraceCloseBtn != null)
            {
                subAgentTraceCloseBtn.onClick.RemoveAllListeners();
                subAgentTraceCloseBtn.onClick.AddListener(() => CloseSubAgentTraceDrawer());
            }

            if (subAgentTraceDrawer != null)
                subAgentTraceDrawer.SetActive(false);

            // Panels boot collapsed via startMinimized = true
            _zenMode = true;

            StartCoroutine(FetchModelsRoutine());
            StartCoroutine(FetchConversationsRoutine());
        }

        private void Update()
        {
            if (Keyboard.current != null && Keyboard.current.tabKey.wasPressedThisFrame && (promptInput == null || !promptInput.isFocused))
            {
                ToggleZenMode();
            }
        }

        public void ToggleZenMode()
        {
            _zenMode = !_zenMode;
            for (int i = 0; i < allPanels.Count; i++)
            {
                if (allPanels[i] != null)
                    allPanels[i].SetMinimized(_zenMode, false);
            }

            if (_zenMode)
            {
                for (int i = 0; i < allDockableWindows.Count; i++)
                {
                    if (allDockableWindows[i] != null)
                        allDockableWindows[i].SetExpanded(false, false);
                }
            }
        }

        public void ToggleVoiceMute()
        {
            if (voicePlayer == null) return;

            voicePlayer.muteVoice = !voicePlayer.muteVoice;
            if (voicePlayer.muteVoice)
            {
                voicePlayer.StopAndClear();
            }

            if (muteButtonLabel != null)
            {
                muteButtonLabel.text = voicePlayer.muteVoice ? "[VOICE // MUTED]" : "[VOICE // ON]";
                muteButtonLabel.color = voicePlayer.muteVoice
                    ? AriaHudTheme.GoldMuted
                    : AriaHudTheme.GoldPrimary;
            }
            if (wsClient != null)
            {
                string stateStr = voicePlayer.muteVoice ? "false" : "true";
                wsClient.SendRawJson("{\"type\":\"set_tts\",\"enabled\":" + stateStr + "}");
            }
        }

        public void SubmitPrompt(string text)
        {
            bool hasAttachment = attachmentUploader != null && attachmentUploader.HasPendingAttachment;
            if (string.IsNullOrWhiteSpace(text) && !hasAttachment) return;

            if (wsClient == null)
            {
                Debug.LogError("[ARIA] SubmitPrompt failed: wsClient reference is null!");
                return;
            }

            string promptToSend = string.IsNullOrWhiteSpace(text) ? "" : text.Trim();
            string displayText = promptToSend;
            string imageDataUrl = "";
            string savedPath = "";
            string fileName = "";

            if (hasAttachment)
            {
                fileName = attachmentUploader.PendingFileName ?? "";
                savedPath = attachmentUploader.PendingSavedPath ?? "";

                if (attachmentUploader.PendingKind == "image")
                {
                    imageDataUrl = attachmentUploader.PendingImageDataUrl ?? "";
                    if (string.IsNullOrEmpty(promptToSend))
                        promptToSend = "Analyze this image.";
                    displayText = $"[IMAGE: {fileName}]\n{promptToSend}";
                }
                else
                {
                    if (string.IsNullOrEmpty(promptToSend))
                        promptToSend = $"Summarize and analyze {fileName}.";

                    displayText = $"[FILE: {fileName}]\n{promptToSend}";

                    if (!string.IsNullOrEmpty(attachmentUploader.PendingExtractedText))
                    {
                        promptToSend =
                            $"[Attached File: {fileName} | Path: {savedPath}]\n" +
                            $"```text\n{attachmentUploader.PendingExtractedText}\n```\n\n" +
                            promptToSend;
                    }
                    else
                    {
                        promptToSend = $"[Attached File saved on disk at: {savedPath}]\n\n{promptToSend}";
                    }
                }

                attachmentUploader.ClearAttachment();
            }

            _startNewPassBlock = false;

            AppendUserTurn(displayText);
            if (!_awaitingClarification)
                StartAssistantTurn();

            SetStreamingState(true);

            string payload = JsonUtility.ToJson(new OutgoingPromptPayload
            {
                type = "user_message",
                session_id = ActiveSessionId,
                prompt = promptToSend,
                model_name = SelectedModelName,
                reasoning_effort = SelectedReasoningEffort,
                image_url = imageDataUrl,
                file_path = savedPath,
                file_name = fileName
            });

            ScrollTranscriptToBottom();

            if (wsClient != null)
                Debug.Log($"[ARIA Outgoing] {payload}");
                wsClient.SendRawJson(payload);

            _awaitingClarification = false;
        }

        public void CancelGeneration()
        {
            if (wsClient != null)
                wsClient.SendRawJson("{\"type\":\"cancel\"}");
        }

        public void TriggerCompaction()
        {
            if (compactButton != null) compactButton.interactable = false;
            SetStatus("COMPACTING // CONTEXT", AriaOrbitalRings.CoreState.Thinking);

            string payload = JsonUtility.ToJson(new CompactPayload
            {
                type = "compact",
                session_id = ActiveSessionId,
                model_name = SelectedModelName
            });

            if (wsClient != null)
                wsClient.SendRawJson(payload);
        }

        public void StartNewConversation()
        {
            ActiveSessionId = Guid.NewGuid().ToString();
            ClearTranscript();
            ClearSubAgentCards();
            CloseSubAgentTraceDrawer();
            _activeTurnBlock = null;
            _startNewPassBlock = false;
            SetStatus("NEW SESSION // READY", AriaOrbitalRings.CoreState.Idle);

            SendSwitchSessionIfNeeded(ActiveSessionId);
        }

        public void RequestSubAgentSync()
        {
            if (wsClient == null || string.IsNullOrEmpty(ActiveSessionId)) return;
            wsClient.SendRawJson(JsonUtility.ToJson(new SyncSubAgentsCommand { session_id = ActiveSessionId }));
        }

        public void CancelSubAgentWorker(string taskId)
        {
            if (wsClient == null || string.IsNullOrEmpty(taskId)) return;
            wsClient.SendRawJson(JsonUtility.ToJson(new CancelSubAgentCommand { task_id = taskId }));
        }

        public void HandleBackendEvent(string rawJson)
        {
            WsEnvelope env = JsonUtility.FromJson<WsEnvelope>(rawJson);
            if (env == null || string.IsNullOrEmpty(env.type)) return;

            switch (env.type)
            {
                case "session_init":
                    if (!string.IsNullOrEmpty(env.session_id))
                    {
                        SetStreamingState(false);
                        SetStatus("ONLINE // READY", AriaOrbitalRings.CoreState.Idle);
                        if (!string.IsNullOrEmpty(ActiveSessionId) && ActiveSessionId != env.session_id)
                        {
                            SendSwitchSessionIfNeeded(ActiveSessionId);
                            StartCoroutine(HydrateSessionAgentsRoutine(ActiveSessionId));
                        }
                        else
                        {
                            ActiveSessionId = env.session_id;
                            _lastSyncedSessionId = env.session_id;
                        }
                    }
                    break;

                case "metadata":
                    UpdateTelemetryUI(rawJson);
                    break;

                case "subagent_update":
                    SubAgentUpdateEvent upd = JsonUtility.FromJson<SubAgentUpdateEvent>(rawJson);
                    if (upd != null && !string.IsNullOrEmpty(upd.task_id))
                        UpsertWorkerCard(upd);
                    break;

                case "subagent_sync":
                    SubAgentSyncEvent sync = JsonUtility.FromJson<SubAgentSyncEvent>(rawJson);
                    if (sync?.workers != null)
                    {
                        for (int i = 0; i < sync.workers.Count; i++)
                            UpsertWorkerCard(sync.workers[i], snapProgress: true);
                    }
                    break;

                case "sim_trade":
                    if (tradingSim != null)
                    {
                        tradingSim.OnRemoteSimTrade(
                            env.symbol,
                            env.side,
                            env.qty,
                            env.fill_price,
                            string.IsNullOrEmpty(env.source) ? "ARIA-MCP" : env.source,
                            env.rationale
                        );
                    }
                    break;

                case "reasoning_chunk":
                    EnsureAssistantTurn();
                    SetStatus("THINKING...", AriaOrbitalRings.CoreState.Thinking);
                    _activeTurnBlock.reasoningBuffer.Append(env.chunk);
                    _activeTurnBlock.reasoningToggleBtn.transform.parent.gameObject.SetActive(true);
                    _activeTurnBlock.reasoningHeaderText.text =
                        (_activeTurnBlock.reasoningExpanded ? "[-]" : "[+]") + " THINKING (" + _activeTurnBlock.reasoningBuffer.Length + " chars)";
                    _activeTurnBlock.reasoningBodyText.text = SanitizeForTmp(_activeTurnBlock.reasoningBuffer.ToString());
                    //ScrollTranscriptToBottom();
                    break;

                case "content_chunk":
                    EnsureAssistantTurn();
                    SetStatus("STREAMING...", AriaOrbitalRings.CoreState.Speaking);
                    _activeTurnBlock.contentBuffer.Append(env.chunk);
                    _activeTurnBlock.contentText.text = SanitizeForTmp(_activeTurnBlock.contentBuffer.ToString());
                    ScrollTranscriptToBottom();
                    break;

                case "tool_call":
                    EnsureAssistantTurn();
                    SetStatus("EXECUTING TOOL", AriaOrbitalRings.CoreState.ToolExecution);
                    _activeTurnBlock.toolCount++;
                    _activeTurnBlock.toolsToggleBtn.transform.parent.gameObject.SetActive(true);
                    _activeTurnBlock.toolsBuffer.AppendLine($"<color={AriaHudTheme.HexGoldPrimary}>[CALL]</color> " + ExtractToolSummary(rawJson));
                    _activeTurnBlock.toolsHeaderText.text =
                        (_activeTurnBlock.toolsExpanded ? "[-]" : "[+]") + " TOOL CALLS (" + _activeTurnBlock.toolCount + ")";
                    _activeTurnBlock.toolsBodyText.text = _activeTurnBlock.toolsBuffer.ToString();
                    break;

                case "tool_result":
                    if (_activeTurnBlock != null)
                    {
                        _activeTurnBlock.toolsBuffer.AppendLine($"<color={AriaHudTheme.HexGoldDark}>[RESULT]</color> " + env.name + ": " + Truncate(env.result, 240));
                        _activeTurnBlock.toolsBodyText.text = SanitizeForTmp(_activeTurnBlock.toolsBuffer.ToString());
                    }
                    _startNewPassBlock = true;
                    break;

                case "status_update":
                    SetStatus("STATUS: " + env.content.ToUpperInvariant(), AriaOrbitalRings.CoreState.Thinking);
                    break;

                case "ask_user":
                    EnsureAssistantTurn();
                    _activeTurnBlock.contentBuffer.Append($"\n<color={AriaHudTheme.HexGoldPrimary}>[CLARIFICATION REQUIRED]</color> " + env.content);
                    _activeTurnBlock.contentText.text = _activeTurnBlock.contentBuffer.ToString();
                    _awaitingClarification = true;
                    SetStreamingState(false);
                    SetStatus("AWAITING CLARIFICATION", AriaOrbitalRings.CoreState.ToolExecution);
                    if (promptInput != null) promptInput.ActivateInputField();
                    ScrollTranscriptToBottom();
                    break;

                case "context_compacted":
                    if (compactButton != null) compactButton.interactable = true;
                    SetStatus("CONTEXT COMPACTED // READY", AriaOrbitalRings.CoreState.Idle);
                    break;

                case "voice_transcribed":
                    string spoken = !string.IsNullOrWhiteSpace(env.text) ? env.text : env.content;
                    if (!string.IsNullOrWhiteSpace(spoken))
                    {
                        _startNewPassBlock = false;
                        AppendUserTurn("[VOICE] " + spoken.Trim());
                        if (!_awaitingClarification)
                            StartAssistantTurn();
                        SetStreamingState(true);
                        _awaitingClarification = false;
                    }
                    break;

                case "audio_chunk":
                    if (voicePlayer != null)
                        voicePlayer.EnqueueBase64Pcm16(env.data, env.sample_rate);
                    break;

                case "done":
                    SetStreamingState(false);
                    SetStatus("ONLINE // READY", AriaOrbitalRings.CoreState.Idle);
                    _activeTurnBlock = null;
                    _startNewPassBlock = false;
                    StartCoroutine(FetchConversationsRoutine());
                    break;

                case "audio_stop":
                case "interrupted":
                    if (voicePlayer != null)
                        voicePlayer.StopAndClear();
                    if (env.type == "interrupted")
                    {
                        if (_activeTurnBlock != null && _activeTurnBlock.contentText != null)
                        {
                            _activeTurnBlock.contentBuffer.Append($"\n<color={AriaHudTheme.HexGoldDark}><i>[INTERRUPTED]</i></color>");
                            _activeTurnBlock.contentText.text = SanitizeForTmp(_activeTurnBlock.contentBuffer.ToString());
                        }
                        SetStreamingState(false);
                        SetStatus("ONLINE // READY", AriaOrbitalRings.CoreState.Idle);
                        _activeTurnBlock = null;
                        _startNewPassBlock = false;
                        StartCoroutine(FetchConversationsRoutine());
                    }
                    break;

                case "error":
                    SetStreamingState(false);
                    SetStatus("ERROR // " + Truncate(env.message, 32), AriaOrbitalRings.CoreState.ToolExecution);
                    _activeTurnBlock = null;
                    break;
            }
        }

        // --- Sub-Agent UI & Telemetry Methods ---
        private void UpsertWorkerCard(SubAgentUpdateEvent evt, bool snapProgress = false)
        {
            Debug.Log($"[SubAgentUI] Upsert session={evt?.session_id} task={evt?.task_id} status={evt?.status} contentNull={subAgentsListContent == null} factoryNull={onCreateWorkerCard == null}");

            if (evt == null || string.IsNullOrEmpty(evt.task_id)) return;

            // Ignore events belonging to a different session
            if (!string.IsNullOrEmpty(evt.session_id) && evt.session_id != ActiveSessionId)
            {
                return;
            }

            if (_activeWorkerCards.TryGetValue(evt.task_id, out SubAgentNodeView existing) && existing == null)
            {
                _activeWorkerCards.Remove(evt.task_id);
                existing = null;
            }
            if (existing != null)
            {
                existing.ApplyState(evt, snapProgress);
                return;
            }
            //if (snapProgress && evt.IsTerminal) return;
            if (subAgentsListContent == null || onCreateWorkerCard == null) return;
            SubAgentNodeView card = onCreateWorkerCard.Invoke(subAgentsListContent);
            if (card == null) return;
            card.Initialize(
                evt,
                taskId => CancelSubAgentWorker(taskId),
                worker => OpenSubAgentTraceDrawer(worker)
            );
            _activeWorkerCards[evt.task_id] = card;

            // At the end of UpsertWorkerCard (AriaHudFeatureManager.cs):
            if (subAgentsListContent != null)
                LayoutRebuilder.ForceRebuildLayoutImmediate(subAgentsListContent);
        }
        private void ClearSubAgentCards()
        {
            foreach (var kvp in _activeWorkerCards)
            {
                if (kvp.Value != null)
                    Destroy(kvp.Value.gameObject);
            }
            _activeWorkerCards.Clear();
        }
        public void OpenSubAgentTraceDrawer(SubAgentUpdateEvent worker)
        {
            _inspectedTaskId = worker.task_id;
            if (subAgentTraceDrawer != null) subAgentTraceDrawer.SetActive(true);
            string shortId = worker.task_id.Length >= 6 ? worker.task_id.Substring(0, 6) : worker.task_id;
            if (subAgentTraceHeader != null)
                subAgentTraceHeader.text = $"TRACE // {worker.agent_role.ToUpperInvariant()} #{shortId}";
            if (_tracePollCoroutine != null) StopCoroutine(_tracePollCoroutine);
            _tracePollCoroutine = StartCoroutine(PollTaskTraceRoutine(worker.task_id));
        }
        public void CloseSubAgentTraceDrawer()
        {
            _inspectedTaskId = null;
            if (_tracePollCoroutine != null)
            {
                StopCoroutine(_tracePollCoroutine);
                _tracePollCoroutine = null;
            }
            if (subAgentTraceDrawer != null) subAgentTraceDrawer.SetActive(false);
        }
        private IEnumerator HydrateSessionAgentsRoutine(string sessionId)
        {
            if (string.IsNullOrEmpty(sessionId)) yield break;
            string url = $"{httpBaseUrl.TrimEnd('/')}/sessions/{UnityWebRequest.EscapeURL(sessionId)}/agents";
            using (UnityWebRequest req = UnityWebRequest.Get(url))
            {
                yield return req.SendWebRequest();
                if (req.result != UnityWebRequest.Result.Success)
                {
                    Debug.LogWarning($"[SubAgentUI] Hydrate failed: {req.error} ({url})");
                    yield break;
                }
                Debug.Log($"[SubAgentUI] Hydrate response: {req.downloadHandler.text}");

                if (sessionId != ActiveSessionId) yield break;

                SubAgentHydrationResponse payload = JsonUtility.FromJson<SubAgentHydrationResponse>(req.downloadHandler.text);
                if (payload?.workers != null)
                {
                    for (int i = 0; i < payload.workers.Count; i++)
                    {
                        payload.workers[i].session_id = sessionId;
                        UpsertWorkerCard(payload.workers[i], snapProgress: true);
                    }
                }
            }
        }
        private IEnumerator PollTaskTraceRoutine(string taskId)
        {
            string url = $"{httpBaseUrl.TrimEnd('/')}/tasks/{UnityWebRequest.EscapeURL(taskId)}/events";
            while (_inspectedTaskId == taskId)
            {
                using (UnityWebRequest req = UnityWebRequest.Get(url))
                {
                    yield return req.SendWebRequest();
                    if (req.result == UnityWebRequest.Result.Success && subAgentTraceBody != null)
                    {
                        SubAgentTaskEventsResponse resp = JsonUtility.FromJson<SubAgentTaskEventsResponse>(req.downloadHandler.text);
                        if (resp?.events != null && resp.events.Count > 0)
                        {
                            var sb = new StringBuilder();
                            for (int i = 0; i < resp.events.Count; i++)
                            {
                                var ev = resp.events[i];
                                string badgeColor = ev.event_type switch
                                {
                                    "tool_call" => AriaHudTheme.HexGoldPrimary,
                                    "tool_result" => AriaHudTheme.HexCyan,
                                    "completion" => AriaHudTheme.HexEmerald,
                                    "error" => AriaHudTheme.HexAlertRed,
                                    _ => AriaHudTheme.HexTextWarm
                                };
                                sb.AppendLine($"<color={badgeColor}>[STEP {ev.step_num} - {ev.event_type.ToUpperInvariant()}] {ev.tool_name}</color>");
                                if (!string.IsNullOrEmpty(ev.payload))
                                {
                                    sb.AppendLine($"<color={AriaHudTheme.HexTextWarm}>{SanitizeForTmp(Truncate(ev.payload, 320))}</color>\n");
                                }
                                if (!string.IsNullOrEmpty(ev.summary))
                                {
                                    sb.AppendLine($"<color={AriaHudTheme.HexTextWarm}>{SanitizeForTmp(Truncate(ev.summary, 320))}</color>\n");
                                }
                            }
                            subAgentTraceBody.text = sb.ToString();
                        }
                        else
                        {
                            subAgentTraceBody.text = $"<color={AriaHudTheme.HexTextWarm}>Awaiting first step event...";
                        }
                    }
                }
                if (_activeWorkerCards.TryGetValue(taskId, out var nodeView) && (nodeView == null || nodeView.IsTerminal))
                    break;
                yield return new WaitForSeconds(2.0f);
            }
        }
        public IEnumerator FetchModelsRoutine()
        {
            using (UnityWebRequest req = UnityWebRequest.Get(httpBaseUrl + "/models"))
            {
                yield return req.SendWebRequest();
                if (req.result != UnityWebRequest.Result.Success || modelDropdown == null) yield break;
                string wrapped = "{\"items\":" + req.downloadHandler.text + "}";
                ModelListWrapper list = JsonUtility.FromJson<ModelListWrapper>(wrapped);
                if (list == null || list.items == null || list.items.Length == 0) yield break;
                _availableModels.Clear();
                List<TMP_Dropdown.OptionData> options = new List<TMP_Dropdown.OptionData>();
                for (int i = 0; i < list.items.Length; i++)
                {
                    _availableModels.Add(list.items[i].name);
                    options.Add(new TMP_Dropdown.OptionData(list.items[i].name));
                }
                modelDropdown.ClearOptions();
                modelDropdown.AddOptions(options);
            }
        }
        public IEnumerator FetchConversationsRoutine()
        {
            string url = httpBaseUrl + "/conversations?user_id=" + UnityWebRequest.EscapeURL(userId) + "&limit=30";
            using (UnityWebRequest req = UnityWebRequest.Get(url))
            {
                yield return req.SendWebRequest();
                if (req.result != UnityWebRequest.Result.Success || sessionsListContent == null) yield break;
                string wrapped = "{\"items\":" + req.downloadHandler.text + "}";
                ConversationListWrapper list = JsonUtility.FromJson<ConversationListWrapper>(wrapped);
                foreach (Transform child in sessionsListContent)
                    Destroy(child.gameObject);
                if (list == null || list.items == null) yield break;
                for (int i = 0; i < list.items.Length; i++)
                {
                    string sid = list.items[i].session_id;
                    string title = string.IsNullOrWhiteSpace(list.items[i].name) ? sid.Substring(0, 8) : list.items[i].name;
                    CreateSessionRowButton(title, sid);
                }
            }
        }
        public IEnumerator LoadConversationRoutine(string sessionId)
        {

            ActiveSessionId = sessionId;
            ClearTranscript();
            ClearSubAgentCards();
            CloseSubAgentTraceDrawer();
            _activeTurnBlock = null;

            StartCoroutine(HydrateSessionAgentsRoutine(sessionId));

            string url = httpBaseUrl + "/conversations/" + UnityWebRequest.EscapeURL(sessionId);
            using (UnityWebRequest req = UnityWebRequest.Get(url))
            {
                yield return req.SendWebRequest();
                if (req.result != UnityWebRequest.Result.Success) yield break;

                ConversationHistoryResponse history = JsonUtility.FromJson<ConversationHistoryResponse>(req.downloadHandler.text);
                if (history != null && history.turns != null)
                {
                    for (int i = 0; i < history.turns.Length; i++)
                    {
                        TurnItem t = history.turns[i];
                        if (t.role == "user")
                        {
                            AppendUserTurn(t.content);
                        }
                        else if (t.role == "assistant")
                        {
                            StartAssistantTurn();
                            if (!string.IsNullOrEmpty(t.reasoning))
                            {
                                _activeTurnBlock.reasoningBuffer.Append(t.reasoning);
                                _activeTurnBlock.reasoningToggleBtn.transform.parent.gameObject.SetActive(true);
                                _activeTurnBlock.reasoningHeaderText.text = "[+] THINKING (" + t.reasoning.Length + " chars)";
                                _activeTurnBlock.reasoningBodyText.text = SanitizeForTmp(t.reasoning);
                            }
                            if (t.tool_calls != null && t.tool_calls.Length > 0)
                            {
                                _activeTurnBlock.toolCount = t.tool_calls.Length;
                                _activeTurnBlock.toolsToggleBtn.transform.parent.gameObject.SetActive(true);
                                for (int tc = 0; tc < t.tool_calls.Length; tc++)
                                {
                                    string fnName = t.tool_calls[tc].function != null ? t.tool_calls[tc].function.name : "tool";
                                    string fnArgs = t.tool_calls[tc].function != null ? t.tool_calls[tc].function.arguments : "";
                                    _activeTurnBlock.toolsBuffer.AppendLine($"<color={AriaHudTheme.HexGoldPrimary}>[CALL]</color> " + fnName + ": " + Truncate(fnArgs, 120));
                                }
                                _activeTurnBlock.toolsHeaderText.text = "[+] TOOL CALLS (" + _activeTurnBlock.toolCount + ")";
                                _activeTurnBlock.toolsBodyText.text = SanitizeForTmp(_activeTurnBlock.toolsBuffer.ToString());
                            }
                            if (!string.IsNullOrEmpty(t.content))
                            {
                                _activeTurnBlock.contentBuffer.Append(t.content);
                                _activeTurnBlock.contentText.text = SanitizeForTmp(t.content);
                            }
                            _activeTurnBlock = null;
                        }
                        else if (t.role == "tool" && _activeTurnBlock != null)
                        {
                            _activeTurnBlock.toolsBuffer.AppendLine($"<color={AriaHudTheme.HexGoldDark}>[RESULT]</color> " + Truncate(t.content, 240)
                            );
                            _activeTurnBlock.toolsBodyText.text = SanitizeForTmp(_activeTurnBlock.toolsBuffer.ToString());
                        }
                    }
                }
                SendSwitchSessionIfNeeded(ActiveSessionId);
                ScrollTranscriptToBottom();
            }
        }

        private Button CreateSmallCopyButton(Transform parent, string labelText = "[COPY]")
        {
            GameObject btnGo = new GameObject("CopyBtn", typeof(RectTransform), typeof(Image), typeof(Button), typeof(LayoutElement));
            btnGo.transform.SetParent(parent, false);
            btnGo.GetComponent<LayoutElement>().minWidth = 58f;
            btnGo.GetComponent<LayoutElement>().preferredWidth = 58f;
            btnGo.GetComponent<Image>().color = AriaHudTheme.ButtonBg;

            GameObject txtGo = new GameObject("Label", typeof(RectTransform), typeof(TextMeshProUGUI));
            txtGo.transform.SetParent(btnGo.transform, false);
            RectTransform rt = txtGo.GetComponent<RectTransform>();
            rt.anchorMin = Vector2.zero;
            rt.anchorMax = Vector2.one;
            rt.offsetMin = Vector2.zero;
            rt.offsetMax = Vector2.zero;

            TextMeshProUGUI tmp = txtGo.GetComponent<TextMeshProUGUI>();
            tmp.fontSize = 10.5f;
            tmp.fontStyle = FontStyles.Bold;
            tmp.alignment = TextAlignmentOptions.Center;
            tmp.color = AriaHudTheme.GoldPrimary;
            tmp.text = labelText;

            return btnGo.GetComponent<Button>();
        }

        private void AppendUserTurn(string prompt)
        {
            if (chatTranscriptContent == null) return;

            GameObject root = new GameObject("UserTurn", typeof(RectTransform), typeof(VerticalLayoutGroup));
            root.transform.SetParent(chatTranscriptContent, false);
            VerticalLayoutGroup vlg = root.GetComponent<VerticalLayoutGroup>();
            vlg.spacing = 2f;
            vlg.childControlWidth = true;
            vlg.childControlHeight = true;
            vlg.childForceExpandHeight = false;

            // Header Row: "YOU:" + [COPY]
            GameObject headerRow = new GameObject("UserHeaderRow", typeof(RectTransform), typeof(HorizontalLayoutGroup), typeof(LayoutElement));
            headerRow.transform.SetParent(root.transform, false);
            headerRow.GetComponent<LayoutElement>().minHeight = 20f;
            HorizontalLayoutGroup hlg = headerRow.GetComponent<HorizontalLayoutGroup>();
            hlg.childControlWidth = true;
            hlg.childControlHeight = true;
            hlg.childForceExpandWidth = false;

            GameObject labelGo = new GameObject("YouLabel", typeof(RectTransform), typeof(TextMeshProUGUI), typeof(LayoutElement));
            labelGo.transform.SetParent(headerRow.transform, false);
            labelGo.GetComponent<LayoutElement>().flexibleWidth = 1f;
            TextMeshProUGUI labelTmp = labelGo.GetComponent<TextMeshProUGUI>();
            labelTmp.fontSize = 14f;
            labelTmp.color = AriaHudTheme.GoldPrimary;
            labelTmp.text = "<b>YOU:</b>";

            Button copyBtn = CreateSmallCopyButton(headerRow.transform);
            TextMeshProUGUI copyLabel = copyBtn.GetComponentInChildren<TextMeshProUGUI>();
            string rawPrompt = prompt;
            copyBtn.onClick.AddListener(() =>
            {
                GUIUtility.systemCopyBuffer = rawPrompt;
                copyLabel.text = "[COPIED]";
            });

            // Plain TextMeshProUGUI body (zero TMP_InputField overhead)
            GameObject bodyGo = new GameObject("UserBody", typeof(RectTransform), typeof(TextMeshProUGUI));
            bodyGo.transform.SetParent(root.transform, false);
            TextMeshProUGUI bodyTmp = bodyGo.GetComponent<TextMeshProUGUI>();
            bodyTmp.fontSize = 14f;
            bodyTmp.color = AriaHudTheme.TextWarm;
            bodyTmp.text = SanitizeForTmp(rawPrompt);
        }

        private void EnsureAssistantTurn()
        {
            if (_activeTurnBlock == null || _startNewPassBlock)
            {
                _startNewPassBlock = false;
                StartAssistantTurn();
            }
        }

        private void CreateAccordion(Transform parent, string title, Color textColor, System.Text.StringBuilder sourceBuffer, out Button toggleBtn, out TextMeshProUGUI headerTmp, out TextMeshProUGUI bodyTmp)
        {
            // Horizontal row holding the expand/collapse bar on left + [COPY] button on right
            GameObject rowGo = new GameObject("AccordionRow", typeof(RectTransform), typeof(HorizontalLayoutGroup), typeof(LayoutElement));
            rowGo.transform.SetParent(parent, false);
            rowGo.GetComponent<LayoutElement>().minHeight = 24f;
            HorizontalLayoutGroup hlg = rowGo.GetComponent<HorizontalLayoutGroup>();
            hlg.spacing = 4f;
            hlg.childControlWidth = true;
            hlg.childControlHeight = true;
            hlg.childForceExpandWidth = false;

            GameObject btnGo = new GameObject("AccordionToggle", typeof(RectTransform), typeof(Image), typeof(Button), typeof(LayoutElement));
            btnGo.transform.SetParent(rowGo.transform, false);
            btnGo.GetComponent<Image>().color = AriaHudTheme.AccordionBg;
            btnGo.GetComponent<LayoutElement>().flexibleWidth = 1f;
            toggleBtn = btnGo.GetComponent<Button>();

            GameObject hTextGo = new GameObject("HeaderText", typeof(RectTransform), typeof(TextMeshProUGUI));
            hTextGo.transform.SetParent(btnGo.transform, false);
            RectTransform hRt = hTextGo.GetComponent<RectTransform>();
            hRt.anchorMin = Vector2.zero;
            hRt.anchorMax = Vector2.one;
            hRt.offsetMin = new Vector2(8f, 0f);
            hRt.offsetMax = new Vector2(-8f, 0f);
            headerTmp = hTextGo.GetComponent<TextMeshProUGUI>();
            headerTmp.fontSize = 12f;
            headerTmp.alignment = TextAlignmentOptions.MidlineLeft;
            headerTmp.color = textColor;
            headerTmp.text = title;

            Button copyBtn = CreateSmallCopyButton(rowGo.transform);
            TextMeshProUGUI copyLabel = copyBtn.GetComponentInChildren<TextMeshProUGUI>();
            copyBtn.onClick.AddListener(() =>
            {
                GUIUtility.systemCopyBuffer = sourceBuffer.ToString();
                copyLabel.text = "[COPIED]";
            });

            // Hide entire row until content arrives
            rowGo.SetActive(false);

            GameObject bTextGo = new GameObject("AccordionBody", typeof(RectTransform), typeof(TextMeshProUGUI));
            bTextGo.transform.SetParent(parent, false);
            bodyTmp = bTextGo.GetComponent<TextMeshProUGUI>();
            bodyTmp.fontSize = 12.5f;
            bodyTmp.fontStyle = FontStyles.Italic;
            bodyTmp.color = textColor;
            bTextGo.SetActive(false);
        }

        private void StartAssistantTurn()
        {
            if (chatTranscriptContent == null) return;

            GameObject root = new GameObject("AssistantTurn", typeof(RectTransform), typeof(VerticalLayoutGroup));
            root.transform.SetParent(chatTranscriptContent, false);
            VerticalLayoutGroup vlg = root.GetComponent<VerticalLayoutGroup>();
            vlg.spacing = 4f;
            vlg.childControlWidth = true;
            vlg.childControlHeight = true;
            vlg.childForceExpandHeight = false;

            AssistantTurnBlock block = new AssistantTurnBlock { root = root };

            // Header row: "ARIA:" on left + [COPY] on right
            GameObject headerRow = new GameObject("AriaHeaderRow", typeof(RectTransform), typeof(HorizontalLayoutGroup), typeof(LayoutElement));
            headerRow.transform.SetParent(root.transform, false);
            headerRow.GetComponent<LayoutElement>().minHeight = 22f;
            HorizontalLayoutGroup hlg = headerRow.GetComponent<HorizontalLayoutGroup>();
            hlg.childControlWidth = true;
            hlg.childControlHeight = true;
            hlg.childForceExpandWidth = false;

            GameObject labelGo = new GameObject("AriaLabel", typeof(RectTransform), typeof(TextMeshProUGUI), typeof(LayoutElement));
            labelGo.transform.SetParent(headerRow.transform, false);
            labelGo.GetComponent<LayoutElement>().flexibleWidth = 1f;
            TextMeshProUGUI labelTmp = labelGo.GetComponent<TextMeshProUGUI>();
            labelTmp.fontSize = 14f;
            labelTmp.color = AriaHudTheme.GoldPrimary;
            labelTmp.text = "<b>ARIA:</b>";

            Button copyRespBtn = CreateSmallCopyButton(headerRow.transform);
            TextMeshProUGUI copyRespLabel = copyRespBtn.GetComponentInChildren<TextMeshProUGUI>();
            copyRespBtn.onClick.AddListener(() =>
            {
                GUIUtility.systemCopyBuffer = block.contentBuffer.ToString();
                copyRespLabel.text = "[COPIED]";
            });

            // Collapsible [Thinking] + [COPY]
            CreateAccordion(root.transform, "[+] THINKING", AriaHudTheme.GoldMuted, block.reasoningBuffer,
                out block.reasoningToggleBtn, out block.reasoningHeaderText, out block.reasoningBodyText);
            block.reasoningToggleBtn.onClick.AddListener(() =>
            {
                block.reasoningExpanded = !block.reasoningExpanded;
                block.reasoningBodyText.gameObject.SetActive(block.reasoningExpanded);
                if (block.reasoningExpanded)
                    block.reasoningBodyText.text = SanitizeForTmp(block.reasoningBuffer.ToString());
                block.reasoningHeaderText.text =
                    (block.reasoningExpanded ? "[-]" : "[+]") + " THINKING (" + block.reasoningBuffer.Length + " chars)";
            });

            // Collapsible [Tool Calls] + [COPY]
            CreateAccordion(root.transform, "[+] TOOL CALLS (0)", AriaHudTheme.GoldPrimary, block.toolsBuffer,
                out block.toolsToggleBtn, out block.toolsHeaderText, out block.toolsBodyText);
            block.toolsToggleBtn.onClick.AddListener(() =>
            {
                block.toolsExpanded = !block.toolsExpanded;
                block.toolsBodyText.gameObject.SetActive(block.toolsExpanded);
                if (block.toolsExpanded)
                    block.toolsBodyText.text = SanitizeForTmp(block.toolsBuffer.ToString());
                block.toolsHeaderText.text = (block.toolsExpanded ? "[-]" : "[+]") + " TOOL CALLS (" + block.toolCount + ")";
            });
            // Plain TextMeshProUGUI response body
            GameObject bodyGo = new GameObject("ContentBody", typeof(RectTransform), typeof(TextMeshProUGUI));
            bodyGo.transform.SetParent(root.transform, false);
            block.contentText = bodyGo.GetComponent<TextMeshProUGUI>();
            block.contentText.fontSize = 14.5f;
            block.contentText.lineSpacing = 4f;
            block.contentText.paragraphSpacing = 14f;
            block.contentText.color = AriaHudTheme.TextWarm;
            _activeTurnBlock = block;
        }

        private void CreateSessionRowButton(string title, string sessionId)
        {
            GameObject go = new GameObject("Session_" + sessionId.Substring(0, 6), typeof(RectTransform), typeof(Image), typeof(Button), typeof(LayoutElement));
            go.transform.SetParent(sessionsListContent, false);
            go.GetComponent<LayoutElement>().minHeight = 28f;
            go.GetComponent<Image>().color = sessionId == ActiveSessionId
                ? AriaHudTheme.SessionActiveBg
                : AriaHudTheme.SessionRowBg;

            GameObject txtGo = new GameObject("Label", typeof(RectTransform), typeof(TextMeshProUGUI));
            txtGo.transform.SetParent(go.transform, false);
            RectTransform rt = txtGo.GetComponent<RectTransform>();
            rt.anchorMin = Vector2.zero;
            rt.anchorMax = Vector2.one;
            rt.offsetMin = new Vector2(8f, 0f);
            rt.offsetMax = new Vector2(-8f, 0f);

            TextMeshProUGUI tmp = txtGo.GetComponent<TextMeshProUGUI>();
            tmp.fontSize = 12f;
            tmp.alignment = TextAlignmentOptions.MidlineLeft;
            tmp.overflowMode = TextOverflowModes.Ellipsis;
            tmp.color = AriaHudTheme.TextWarm;
            tmp.text = title;

            go.GetComponent<Button>().onClick.AddListener(() => StartCoroutine(LoadConversationRoutine(sessionId)));
        }

        private void UpdateTelemetryUI(string rawJson)
        {
            MetadataEnvelope meta = JsonUtility.FromJson<MetadataEnvelope>(rawJson);
            if (meta == null || meta.metrics == null || telemetrySummaryText == null) return;

            string warnHex = AriaHudTheme.HexGoldPrimary;
            switch (meta.metrics.warning)
            {
                case "high":
                    warnHex = AriaHudTheme.HexAlertRed;
                    break;
                case "medium":
                    warnHex = AriaHudTheme.HexWarningAmber;
                    break;
            }

            string warnLabel = string.IsNullOrEmpty(meta.metrics.warning) ? "LOW" : meta.metrics.warning.ToUpperInvariant();

            telemetrySummaryText.text =
                "RAW TOKENS: <b>" + meta.metrics.total_raw.ToString("N0") + "</b>\n" +
                "COMPRESSED: <b>" + meta.metrics.total_compressed.ToString("N0") + "</b>\n" +
                "EFFICIENCY: <b>" + meta.metrics.efficiency.ToString("P0") + "</b>\n" +
                "PRESSURE: <color=" + warnHex + "><b>" + warnLabel + "</b></color>";

            if (segmentsListContent == null || meta.context_segments == null) return;
            foreach (Transform child in segmentsListContent)
                Destroy(child.gameObject);

            for (int i = 0; i < meta.context_segments.Length; i++)
            {
                SegmentDto seg = meta.context_segments[i];
                GameObject row = new GameObject("Seg_" + seg.original_index, typeof(RectTransform), typeof(TextMeshProUGUI));
                row.transform.SetParent(segmentsListContent, false);
                TextMeshProUGUI tmp = row.GetComponent<TextMeshProUGUI>();
                tmp.fontSize = 11.5f;
                tmp.color = AriaHudTheme.GoldSegment;
                tmp.text = "#" + seg.original_index + " [" + seg.level + "] " + seg.compressed_count + "/" + seg.token_count + " tok";
            }
        }

        private void SetStreamingState(bool streaming)
        {
            if (stopButton != null) stopButton.gameObject.SetActive(streaming);
        }

        private void SetStatus(string text, AriaOrbitalRings.CoreState state)
        {
            if (statusBadgeText != null) statusBadgeText.text = text;
            if (orbitalRings != null) orbitalRings.SetState(state);
        }

        private void ClearTranscript()
        {
            if (chatTranscriptContent == null) return;
            foreach (Transform child in chatTranscriptContent)
                Destroy(child.gameObject);
        }

        private void ScrollTranscriptToBottom()
        {
            if (chatScrollRect != null)
            {
                Canvas.ForceUpdateCanvases();
                chatScrollRect.verticalNormalizedPosition = 0f;
            }
        }

        private static string ExtractToolSummary(string json)
        {
            int idx = json.IndexOf("\"name\"", StringComparison.Ordinal);
            if (idx < 0) return "tool_call";
            return Truncate(json.Substring(idx), 80);
        }

        private static string SanitizeForTmp(string text)
        {
            if (string.IsNullOrEmpty(text)) return text;
            string cleaned = text
                .Replace("\u2705", "[OK]")   // ✅
                .Replace("\u274C", "[X]")    // ❌
                .Replace("\u26A0\uFE0F", "[!]") // ⚠️
                .Replace("\u26A0", "[!]")    // ⚠
                .Replace("\u2713", "[OK]")   // ✓
                .Replace("\u2714", "[OK]")   // ✔
                .Replace("\u2715", "[X]")    // ✕
                .Replace("\u2716", "[X]")    // ✖
                .Replace("\u2717", "[X]")    // ✗
                .Replace("\u2718", "[X]")    // ✘
                .Replace("\u2022", "-")      // •
                .Replace("\u2014", "--")     // —
                .Replace("\u2013", "-")      // –
                .Replace("\u2026", "...")    // …
                .Replace("\u2586", ">");
                
            cleaned = System.Text.RegularExpressions.Regex.Replace(cleaned, @"\*\*(.+?)\*\*", "<b>$1</b>");
            return cleaned;
        }

        private static string Truncate(string s, int max)
        {
            if (string.IsNullOrEmpty(s)) return "";
            return s.Length <= max ? s : s.Substring(0, max) + "...";
        }

        public void SetConnectedState(bool isConnected)
        {
            if (interactiveHudGroup != null)
            {
                interactiveHudGroup.interactable = isConnected;
                interactiveHudGroup.blocksRaycasts = isConnected;
                interactiveHudGroup.alpha = isConnected ? 1f : 0.45f; // Dimmed while connecting
            }

            if (promptInput != null)
            {
                promptInput.interactable = isConnected;
                if (isConnected)
                {
                    promptInput.ActivateInputField();
                }
            }

            if (orbitalRings != null)
            {
                orbitalRings.SetState(isConnected
                    ? AriaOrbitalRings.CoreState.Idle
                    : AriaOrbitalRings.CoreState.Thinking);
            }
        }

        private void SendSwitchSessionIfNeeded(string sessionId)
        {
            if (wsClient == null || string.IsNullOrEmpty(sessionId) || _lastSyncedSessionId == sessionId)
                return;
            _lastSyncedSessionId = sessionId;
            wsClient.SendRawJson(JsonUtility.ToJson(new SwitchSessionPayload
            {
                type = "switch_session",
                session_id = sessionId
            }));
        }

        public void SubmitVoicePrompt(string transcribedText)
        {
            if (string.IsNullOrWhiteSpace(transcribedText) || wsClient == null) return;

            string clean = transcribedText.Trim();
            _startNewPassBlock = false;
            AppendUserTurn("[VOICE] " + clean);
            if (!_awaitingClarification)
                StartAssistantTurn();

            SetStreamingState(true);

            string payload = JsonUtility.ToJson(new OutgoingPromptPayload
            {
                type = "voice_message",
                session_id = ActiveSessionId,
                prompt = clean,
                model_name = SelectedModelName,
                reasoning_effort = SelectedReasoningEffort,
                image_url = "",
                file_path = "",
                file_name = ""
            });
            wsClient.SendRawJson(payload);

            ScrollTranscriptToBottom();

            _awaitingClarification = false;
        }

        public void CycleReasoningEffort()
        {
            _reasoningEffortIndex = (_reasoningEffortIndex + 1) % ReasoningEffortTiers.Length;
            RefreshReasoningEffortLabel();
        }

        public void RefreshReasoningEffortLabel()
        {
            if (reasoningEffortLabel == null) return;
            string current = SelectedReasoningEffort;
            if (string.IsNullOrEmpty(current))
            {
                reasoningEffortLabel.text = "[THINK // AUTO]";
                reasoningEffortLabel.color = AriaHudTheme.GoldMuted;
            }
            else
            {
                reasoningEffortLabel.text = $"[THINK // {current.ToUpperInvariant()}]";
                reasoningEffortLabel.color = AriaHudTheme.StatusRunning;
            }
        }

        #region SERIALIZABLE CLASSES

        [Serializable] private class OutgoingPromptPayload { public string type; public string session_id; public string prompt; public string model_name; public string reasoning_effort; public string image_url; public string file_path; public string file_name; }
        [Serializable] private class CompactPayload { public string type; public string session_id; public string model_name; }
        [Serializable] private class SwitchSessionPayload { public string type; public string session_id; }
        [Serializable] private class WsEnvelope { public string type; public string session_id; public string chunk; public string content; public string text; public string name; public string result; public string message; public int sample_rate; public string data; // Simulated Trading ("sim_trade") fields
            public string order_id;
            public string symbol;
            public string side;
            public float qty;
            public float fill_price;
            public float realized_pnl;
            public string source;
            public string rationale;
        }
        [Serializable] private class ModelItem { public string name; public string id; }
        [Serializable] private class ModelListWrapper { public ModelItem[] items; }
        [Serializable] private class ConvItem { public string session_id; public string name; }
        [Serializable] private class ConversationListWrapper { public ConvItem[] items; }
        [Serializable] private class TurnItem { public string role; public string content; public string reasoning; public ToolCallDto[] tool_calls; }
        [Serializable] private class ConversationHistoryResponse { public TurnItem[] turns; }
        [Serializable] private class MetricsDto { public int total_raw; public int total_compressed; public float efficiency; public string warning; }
        [Serializable] private class SegmentDto { public int original_index; public string level; public int token_count; public int compressed_count; }
        [Serializable] private class MetadataEnvelope { public MetricsDto metrics; public SegmentDto[] context_segments; }
        [Serializable] private class ToolCallFnDto { public string name; public string arguments; }
        [Serializable] private class ToolCallDto { public string id; public string type; public ToolCallFnDto function; }
        [Serializable] public class SubAgentUpdateEvent { public string type; public long timestamp_ms; public string session_id; public string task_id; public string parent_task_id; public int spawn_turn_id; public string agent_role; public string model_name; public string status; public int progress_pct; public string current_step; public string active_tool; public string objective; public string result_summary; public string artifact_path; public int tokens_used; public long elapsed_ms; public bool IsTerminal => status == "completed" || status == "failed" || status == "cancelled"; }
        [Serializable] public class SubAgentSyncEvent { public string type; public string session_id; public List<SubAgentUpdateEvent> workers = new List<SubAgentUpdateEvent>(); }
        [Serializable] public class SubAgentHydrationResponse { public string session_id; public List<SubAgentUpdateEvent> workers = new List<SubAgentUpdateEvent>(); }
        [Serializable] public class SubAgentTaskEventItem { public long id; public string task_id; public int step_num; public string event_type; public string tool_name; public string summary; public string payload; public int tokens_delta; public string created_at; }
        [Serializable] public class SubAgentTaskEventsResponse { public string task_id; public List<SubAgentTaskEventItem> events = new List<SubAgentTaskEventItem>(); }
        [Serializable] private class CancelSubAgentCommand { public string type = "cancel_subagent"; public string task_id; }
        [Serializable] private class SyncSubAgentsCommand { public string type = "sync_subagents"; public string session_id; }

        #endregion
    }

    public class SubAgentNodeView : MonoBehaviour
    {
        private TMP_Text _roleTitleText;
        private TMP_Text _objectiveText;
        private TMP_Text _currentStepText;
        private TMP_Text _telemetryStatsText;
        private Slider _progressSlider;
        private Image _fillImage;
        private Image _statusBadgeImage;
        private CanvasGroup _canvasGroup;
        private Button _inspectButton;
        private Button _cancelButton;
        private Button _pinButton;
        private string _taskId;
        private AriaHudFeatureManager.SubAgentUpdateEvent _latestState;
        private float _targetProgress;
        private float _displayedProgress;
        private float _localElapsedSeconds;
        //private float _terminalTimer;
        public bool IsTerminal => _latestState != null && _latestState.IsTerminal;
        private bool _isPinned;
        private Action<string> _onCancelRequested;
        private Action<AriaHudFeatureManager.SubAgentUpdateEvent> _onInspectRequested;
        //private const float AutoDismissSeconds = 10f;
        public void BindProceduralReferences(TMP_Text roleTitle, TMP_Text objective, TMP_Text currentStep, TMP_Text stats, Slider slider, Image fill, Image dot, CanvasGroup cg, Button inspectBtn, Button cancelBtn, Button pinBtn)
        {
            _roleTitleText = roleTitle;
            _objectiveText = objective;
            _currentStepText = currentStep;
            _telemetryStatsText = stats;
            _progressSlider = slider;
            _fillImage = fill;
            _statusBadgeImage = dot;
            _canvasGroup = cg;
            _inspectButton = inspectBtn;
            _cancelButton = cancelBtn;
            _pinButton = pinBtn;
        }
        public void Initialize(AriaHudFeatureManager.SubAgentUpdateEvent initialData, Action<string> onCancelRequested, Action<AriaHudFeatureManager.SubAgentUpdateEvent> onInspectRequested)
        {
            _taskId = initialData.task_id;
            _onCancelRequested = onCancelRequested;
            _onInspectRequested = onInspectRequested;
            if (_inspectButton != null)
            {
                _inspectButton.onClick.RemoveAllListeners();
                _inspectButton.onClick.AddListener(() =>
                {
                    if (_latestState != null) _onInspectRequested?.Invoke(_latestState);
                });
            }
            if (_cancelButton != null)
            {
                _cancelButton.onClick.RemoveAllListeners();
                _cancelButton.onClick.AddListener(() => _onCancelRequested?.Invoke(_taskId));
            }
            if (_pinButton != null)
            {
                _pinButton.onClick.RemoveAllListeners();
                _pinButton.onClick.AddListener(TogglePin);
            }
            ApplyState(initialData, snapProgress: true);
        }
        public void ApplyState(AriaHudFeatureManager.SubAgentUpdateEvent data, bool snapProgress = false)
        {
            _latestState = data;
            _targetProgress = Mathf.Clamp01(data.progress_pct / 100f);
            if (snapProgress)
            {
                _displayedProgress = _targetProgress;
                if (_progressSlider != null) _progressSlider.value = _displayedProgress;
            }
            _localElapsedSeconds = data.elapsed_ms / 1000f;
            if (_roleTitleText != null)
            {
                string shortId = data.task_id.Length >= 6 ? data.task_id.Substring(0, 6) : data.task_id;
                _roleTitleText.text = $"{data.agent_role.ToUpperInvariant()}  <color={AriaHudTheme.HexGoldMuted}>#{shortId}";
            }
            if (_objectiveText != null && !string.IsNullOrEmpty(data.objective))
                _objectiveText.text = data.objective;
            if (_currentStepText != null)
            {
                _currentStepText.text = !string.IsNullOrEmpty(data.result_summary) && data.status == "completed"
                ? data.result_summary
                : data.current_step;
            }
            Color accent = ResolveStatusColor(data.status);
            if (_fillImage != null) _fillImage.color = accent;
            if (_statusBadgeImage != null) _statusBadgeImage.color = accent;
            if (_cancelButton != null)
                _cancelButton.gameObject.SetActive(!data.IsTerminal);
            RefreshStatsLabel();
        }
        private void Update()
        {
            if (_latestState == null) return;
            if (_progressSlider != null && !Mathf.Approximately(_displayedProgress, _targetProgress))
            {
                _displayedProgress = Mathf.Lerp(_displayedProgress, _targetProgress, Time.deltaTime * 8f);
                _progressSlider.value = _displayedProgress;
            }
            
            if (!_latestState.IsTerminal)
            {
                _localElapsedSeconds += Time.deltaTime;
                RefreshStatsLabel();
            }
            /*
            else if (!_isPinned)
            {
                _terminalTimer += Time.deltaTime;
                if (_terminalTimer >= AutoDismissSeconds - 1.5f && _canvasGroup != null)
                {
                    _canvasGroup.alpha = Mathf.InverseLerp(AutoDismissSeconds, AutoDismissSeconds - 1.5f, _terminalTimer);
                }
                if (_terminalTimer >= AutoDismissSeconds)
                    Destroy(gameObject);
            }
            */
        }
        private void RefreshStatsLabel()
        {
            if (_telemetryStatsText == null || _latestState == null) return;
            string tokStr = _latestState.tokens_used >= 1000
            ? $"{_latestState.tokens_used / 1000f:F1}k tok"
            : $"{_latestState.tokens_used} tok";
            _telemetryStatsText.text = $"{_latestState.progress_pct}% - {tokStr} - {_localElapsedSeconds:F1}s";
        }
        private void TogglePin()
        {
            _isPinned = !_isPinned;
            //_terminalTimer = 0f;
            if (_canvasGroup != null) _canvasGroup.alpha = 1f;
            var btnTxt = _pinButton != null ? _pinButton.GetComponentInChildren<TMP_Text>() : null;
            if (btnTxt != null) btnTxt.text = _isPinned ? "PIN*" : "PIN";
        }
        private Color ResolveStatusColor(string status)
        {
            return status switch
            {
                "queued" => AriaHudTheme.StatusQueued,
                "running" => AriaHudTheme.StatusRunning,
                "completed" => AriaHudTheme.StatusCompleted,
                "failed" => AriaHudTheme.StatusFailed,
                "cancelled" => AriaHudTheme.StatusCancelled,
                _ => AriaHudTheme.StatusRunning
            };
        }
    }
}