using System;
using System.Collections;
using System.Collections.Generic;
using System.Text;
using TMPro;
using UnityEngine;
using UnityEngine.Networking;
using UnityEngine.UI;

namespace ARIA.HUD
{
    public class AriaFileEditorController : MonoBehaviour
    {
        [Serializable]
        private class TreeNode
        {
            public string name;
            public string path;
            public bool is_dir;
            public int depth;
            public List<TreeNode> children = new List<TreeNode>();
        }

        [Header("References")]
        [SerializeField] private AriaHudPanelsBuilder panelsBuilder;
        [SerializeField] private string backendBaseUrl = "http://localhost:8001";
        [SerializeField] private string defaultRoot = "workspace";

        [Header("Streaming & Chunking")]
        [SerializeField] private float streamFlushInterval = 0.066f; // ~15 Hz throttle
        [SerializeField] private int streamWindowLines = 120;
        [SerializeField] private int charsPerTmpBlock = 6500;

        private RectTransform _windowBody;
        private bool _uiBuilt = false;

        // Tree state
        private readonly List<TreeNode> _rootNodes = new List<TreeNode>();
        private readonly HashSet<string> _expandedDirs = new HashSet<string> { "workspace" };
        private readonly List<Button> _treeRowPool = new List<Button>();
        private RectTransform _treeContent;

        // Active file & lock state
        private string _activePath = "";
        private string _rawContent = "";
        private bool _isDiffView = false;
        private bool _isEditMode = false;
        private bool _streamDirty = false;
        private float _lastStreamFlushTime = 0f;
        private readonly HashSet<string> _generatingPaths = new HashSet<string>();
        private readonly StringBuilder _streamBuffer = new StringBuilder();

        // UI widgets
        private TextMeshProUGUI _headerStatusText;
        private TextMeshProUGUI _lockBadgeText;
        private Button _saveBtn;
        private Button _editToggleBtn;
        private TextMeshProUGUI _editToggleLabel;
        private TMP_InputField _newNodeInput;
        private TMP_InputField _editorInputField;
        private ScrollRect _viewerScrollRect;
        private RectTransform _viewerContent;
        private readonly List<TextMeshProUGUI> _viewerTextBlocks = new List<TextMeshProUGUI>();

        private void Start()
        {
            if (panelsBuilder == null) panelsBuilder = GetComponent<AriaHudPanelsBuilder>();
            if (panelsBuilder == null) return;

            if (panelsBuilder.IsLeftAdminBuilt)
            {
                RegisterDockableWindow();
            }
            else
            {
                panelsBuilder.OnLeftAdminBuilt += RegisterDockableWindow;
            }
        }

        private void OnDestroy()
        {
            if (panelsBuilder != null)
                panelsBuilder.OnLeftAdminBuilt -= RegisterDockableWindow;
        }

        private void RegisterDockableWindow()
        {
            if (_windowBody != null || panelsBuilder == null || panelsBuilder.LeftAdminRoot == null)
                return;

            var win = panelsBuilder.CreateDockableWindowOnParent(
                panelsBuilder.LeftAdminRoot,
                "LiveFileEditorWindow",
                "WORKSPACE // LIVE CODE & FILES",
                new Vector2(1280f, 720f),
                out _windowBody
            );

            var featureMgr = GetComponent<AriaHudFeatureManager>();
            if (featureMgr != null && win != null)
                featureMgr.allDockableWindows.Add(win);

            if (_windowBody != null)
            {
                StartCoroutine(WatchFirstOpenRoutine());
            }
        }

        private IEnumerator WatchFirstOpenRoutine()
        {
            while (_windowBody != null && !_windowBody.gameObject.activeInHierarchy)
                yield return new WaitForSecondsRealtime(0.25f);

            EnsureBuiltAndLoaded();
        }

        private void EnsureBuiltAndLoaded()
        {
            if (_uiBuilt || _windowBody == null) return;
            _uiBuilt = true;
            BuildEditorUI(_windowBody);
            StartCoroutine(FetchFileTree());
        }

        private void Update()
        {
            if (!_streamDirty) return;
            if (Time.unscaledTime - _lastStreamFlushTime < streamFlushInterval) return;

            _lastStreamFlushTime = Time.unscaledTime;
            _streamDirty = false;
            RenderStreamingWindow();
        }

        // --- WebSocket Event Entry Points (wire into AriaEventRouter) ---

        public void OnFileStreamStart(string path, string mode, string initialContent, string oldStr, string newStr)
        {
            EnsureBuiltAndLoaded();
            _generatingPaths.Add(path);
            _activePath = path;
            _isEditMode = false;
            _isDiffView = mode == "diff";
            _streamBuffer.Clear();

            if (_isDiffView)
            {
                foreach (var l in (oldStr ?? "").Split('\n')) _streamBuffer.Append("- ").Append(l).Append('\n');
                foreach (var l in (newStr ?? "").Split('\n')) _streamBuffer.Append("+ ").Append(l).Append('\n');
            }
            else if (!string.IsNullOrEmpty(initialContent))
            {
                _streamBuffer.Append(initialContent);
            }

            _rawContent = _streamBuffer.ToString();
            _streamDirty = true;
            UpdateLockUI();
        }

        public void OnFileStreamChunk(string path, string chunk)
        {
            if (!_generatingPaths.Contains(path))
                _generatingPaths.Add(path);

            if (_activePath == path)
            {
                _streamBuffer.Append(chunk);
                _rawContent = _streamBuffer.ToString();
                _streamDirty = true;
            }
        }

        public void OnFileStreamEnd(string path)
        {
            _generatingPaths.Remove(path);
            if (_activePath == path)
            {
                _streamDirty = false;
                _isDiffView = false;
                UpdateLockUI();
                StartCoroutine(FetchFileContent(path));
            }
            StartCoroutine(FetchFileTree());
        }

        public void OnDiskWatcherEvent(string evKind, string path, bool isDir)
        {
            if (!_uiBuilt) return;
            StartCoroutine(FetchFileTree());
            if (!isDir && path == _activePath && !_generatingPaths.Contains(path) && !_isEditMode)
            {
                StartCoroutine(FetchFileContent(path));
            }
        }

        // --- UI Construction ---

        private void BuildEditorUI(RectTransform body)
        {
            // Top Toolbar
            var topBar = CreateBox(body, "EditorTopBar", AriaHudTheme.HeaderBg,
                new Vector2(0f, 1f), new Vector2(1f, 1f), new Vector2(12f, -48f), new Vector2(-12f, -10f));

            _headerStatusText = CreateText(topBar, "ActiveFileLabel", 11.5f, FontStyles.Bold, TextAlignmentOptions.MidlineLeft, AriaHudTheme.GoldPrimary);
            _headerStatusText.rectTransform.offsetMin = new Vector2(12f, 0f);
            _headerStatusText.rectTransform.offsetMax = new Vector2(-460f, 0f);
            _headerStatusText.text = "NO FILE SELECTED";

            _lockBadgeText = CreateText(topBar, "LockBadge", 10.5f, FontStyles.Bold, TextAlignmentOptions.MidlineRight, AriaHudTheme.StatusCompleted);
            _lockBadgeText.rectTransform.offsetMin = new Vector2(0f, 0f);
            _lockBadgeText.rectTransform.offsetMax = new Vector2(-280f, 0f);
            _lockBadgeText.text = "[READY]";

            _editToggleBtn = panelsBuilder.CreateButton(topBar, "EditToggleBtn", "[MODE: VIEW]",
                new Vector2(1f, 0.5f), new Vector2(-150f, 0f), new Vector2(120f, 26f));
            _editToggleBtn.GetComponent<RectTransform>().pivot = new Vector2(1f, 0.5f);
            _editToggleLabel = _editToggleBtn.GetComponentInChildren<TextMeshProUGUI>();
            _editToggleBtn.onClick.AddListener(ToggleEditMode);

            _saveBtn = panelsBuilder.CreateButton(topBar, "SaveBtn", "[SAVE DISK]",
                new Vector2(1f, 0.5f), new Vector2(-10f, 0f), new Vector2(130f, 26f));
            _saveBtn.GetComponent<RectTransform>().pivot = new Vector2(1f, 0.5f);
            _saveBtn.onClick.AddListener(() => StartCoroutine(SaveActiveFile()));

            // Left Pane: Collapsible File Tree + CRUD
            var treePane = CreateBox(body, "FileTreePane", AriaHudTheme.PanelBg,
                new Vector2(0f, 0f), new Vector2(0.28f, 1f), new Vector2(12f, 12f), new Vector2(-6f, -56f));

            _newNodeInput = CreateInputField(treePane, "NewNodeInput", "",
                new Vector2(0.5f, 1f), new Vector2(0f, -8f), new Vector2(320f, 24f), "path/file.py or dir/");

            var addFileBtn = panelsBuilder.CreateButton(treePane, "AddFileBtn", "[+ FILE]",
                new Vector2(0f, 1f), new Vector2(10f, -38f), new Vector2(96f, 22f));
            addFileBtn.GetComponent<RectTransform>().pivot = new Vector2(0f, 1f);
            addFileBtn.onClick.AddListener(() => CreateNodeFromInput(false));

            var addDirBtn = panelsBuilder.CreateButton(treePane, "AddDirBtn", "[+ DIR]",
                new Vector2(0f, 1f), new Vector2(114f, -38f), new Vector2(96f, 22f));
            addDirBtn.GetComponent<RectTransform>().pivot = new Vector2(0f, 1f);
            addDirBtn.onClick.AddListener(() => CreateNodeFromInput(true));

            var delBtn = panelsBuilder.CreateButton(treePane, "DelNodeBtn", "[DEL]",
                new Vector2(1f, 1f), new Vector2(-10f, -38f), new Vector2(86f, 22f));
            delBtn.GetComponent<RectTransform>().pivot = new Vector2(1f, 1f);
            delBtn.GetComponent<Image>().color = AriaHudTheme.DangerBg;
            delBtn.onClick.AddListener(() =>
            {
                if (!string.IsNullOrEmpty(_activePath))
                    StartCoroutine(DeleteNode(_activePath));
            });

            panelsBuilder.CreateScrollArea(treePane, new Vector2(8f, 8f), new Vector2(-8f, -68f), out _treeContent);

            // Right Pane: Multi-Block Chunked Viewer + TMP_InputField Editor
            var codePane = CreateBox(body, "CodeViewerPane", AriaHudTheme.HeaderBgSolid,
                new Vector2(0.28f, 0f), new Vector2(1f, 1f), new Vector2(6f, 12f), new Vector2(-12f, -56f));

            var scroll = panelsBuilder.CreateScrollArea(codePane, new Vector2(10f, 10f), new Vector2(-10f, -10f), out _viewerContent);
            _viewerScrollRect = scroll;

            // Plain-text editor overlay (activated when user switches to EDIT mode while unlocked)
            _editorInputField = CreateMultilineEditor(codePane, "CodeEditorInput");
            _editorInputField.gameObject.SetActive(false);

            UpdateLockUI();
        }

        // --- Rendering: Sliding Window (Streaming) vs Multi-Block TMP Chunking (Completed) ---

        private void RenderStreamingWindow()
        {
            if (_viewerContent == null) return;
            string[] lines = _rawContent.Split('\n');
            int start = Mathf.Max(0, lines.Length - streamWindowLines);
            string tail = string.Join("\n", lines, start, lines.Length - start);
            string formatted = AriaCodeFormatter.Format(_activePath, tail, _isDiffView);

            SetViewerBlocks(new List<string> { formatted });
            if (_viewerScrollRect != null)
                _viewerScrollRect.verticalNormalizedPosition = 0f; // Auto-follow tail
        }

        private void RenderFullDocumentChunked()
        {
            if (_viewerContent == null) return;
            string formatted = AriaCodeFormatter.Format(_activePath, _rawContent, _isDiffView);
            List<string> chunks = AriaCodeFormatter.ChunkFormattedText(formatted, charsPerTmpBlock);
            SetViewerBlocks(chunks);
        }

        private void SetViewerBlocks(List<string> chunks)
        {
            while (_viewerTextBlocks.Count < chunks.Count)
            {
                int idx = _viewerTextBlocks.Count;
                var txt = CreateText(_viewerContent, $"CodeBlock_{idx}", 11.5f, FontStyles.Normal, TextAlignmentOptions.TopLeft, AriaHudTheme.TextWarm);
                txt.richText = true;
                txt.textWrappingMode = TextWrappingModes.NoWrap;
                var fitter = txt.gameObject.AddComponent<ContentSizeFitter>();
                fitter.horizontalFit = ContentSizeFitter.FitMode.PreferredSize;
                fitter.verticalFit = ContentSizeFitter.FitMode.PreferredSize;
                _viewerTextBlocks.Add(txt);
            }

            for (int i = 0; i < _viewerTextBlocks.Count; i++)
            {
                bool active = i < chunks.Count;
                _viewerTextBlocks[i].gameObject.SetActive(active);
                if (active)
                    _viewerTextBlocks[i].text = chunks[i];
            }
        }

        private void ToggleEditMode()
        {
            if (string.IsNullOrEmpty(_activePath) || _generatingPaths.Contains(_activePath))
                return;

            _isEditMode = !_isEditMode;
            if (_isEditMode)
            {
                _editorInputField.text = _rawContent;
                _editorInputField.gameObject.SetActive(true);
                _viewerScrollRect.gameObject.SetActive(false);
            }
            else
            {
                _rawContent = _editorInputField.text;
                _editorInputField.gameObject.SetActive(false);
                _viewerScrollRect.gameObject.SetActive(true);
                RenderFullDocumentChunked();
            }
            UpdateLockUI();
        }

        private void UpdateLockUI()
        {
            bool locked = !string.IsNullOrEmpty(_activePath) && _generatingPaths.Contains(_activePath);
            if (_headerStatusText != null)
                _headerStatusText.text = string.IsNullOrEmpty(_activePath) ? "NO FILE SELECTED" : _activePath;

            if (_lockBadgeText != null)
            {
                _lockBadgeText.text = locked ? "[MODEL STREAMING // READ-ONLY]" : "[DISK SYNCED // EDITABLE]";
                _lockBadgeText.color = locked ? AriaHudTheme.StatusFailed : AriaHudTheme.StatusCompleted;
            }

            if (_saveBtn != null) _saveBtn.interactable = !locked && !string.IsNullOrEmpty(_activePath);
            if (_editToggleBtn != null) _editToggleBtn.interactable = !locked && !string.IsNullOrEmpty(_activePath);
            if (_editToggleLabel != null) _editToggleLabel.text = _isEditMode ? "[MODE: EDIT]" : "[MODE: VIEW]";
        }

        // --- Backend REST Operations ---

        private IEnumerator FetchFileTree()
        {
            string url = $"{backendBaseUrl.TrimEnd('/')}/files/tree?root={UnityWebRequest.EscapeURL(defaultRoot)}";
            using (UnityWebRequest req = UnityWebRequest.Get(url))
            {
                yield return req.SendWebRequest();
                if (req.result == UnityWebRequest.Result.Success)
                {
                    ParseAndRenderTree(req.downloadHandler.text);
                }
            }
        }

        private void ParseAndRenderTree(string json)
        {
            _rootNodes.Clear();
            int idx = 0;
            while ((idx = json.IndexOf("\"name\":", idx, StringComparison.Ordinal)) >= 0)
            {
                string name = ExtractString(json, idx, "name");
                string path = ExtractString(json, idx, "path");
                bool isDir = ExtractBool(json, idx, "is_dir");
                int depth = Mathf.Max(0, path.Split('/').Length - 2);
                if (!string.IsNullOrEmpty(path))
                    _rootNodes.Add(new TreeNode { name = name, path = path, is_dir = isDir, depth = depth });
                idx += 10;
            }
            RebuildTreeRows();
        }

        private void RebuildTreeRows()
        {
            if (_treeContent == null) return;
            var visible = new List<TreeNode>();
            foreach (var node in _rootNodes)
            {
                if (IsNodeVisible(node.path))
                    visible.Add(node);
            }

            while (_treeRowPool.Count < visible.Count)
            {
                var btn = panelsBuilder.CreateButton(_treeContent, $"TreeRow_{_treeRowPool.Count}", "", Vector2.zero, Vector2.zero, new Vector2(0f, 26f));
                var le = btn.gameObject.AddComponent<LayoutElement>();
                le.minHeight = 26f;
                le.preferredHeight = 26f;
                var lbl = btn.GetComponentInChildren<TextMeshProUGUI>();
                lbl.alignment = TextAlignmentOptions.MidlineLeft;
                lbl.fontSize = 10.5f;
                lbl.rectTransform.offsetMin = new Vector2(8f, 0f);
                lbl.rectTransform.offsetMax = new Vector2(-8f, 0f);
                _treeRowPool.Add(btn);
            }

            for (int i = 0; i < _treeRowPool.Count; i++)
            {
                bool active = i < visible.Count;
                _treeRowPool[i].gameObject.SetActive(active);
                if (!active) continue;

                var node = visible[i];
                var btn = _treeRowPool[i];
                var lbl = btn.GetComponentInChildren<TextMeshProUGUI>();
                string indent = new string(' ', node.depth * 3);
                string prefix = node.is_dir ? (_expandedDirs.Contains(node.path) ? "[-] " : "[+] ") : "    ";
                lbl.text = $"{indent}{prefix}{node.name}";
                lbl.color = node.is_dir ? AriaHudTheme.DirTint : (node.path == _activePath ? AriaHudTheme.GoldPrimary : AriaHudTheme.TextWarm);

                btn.onClick.RemoveAllListeners();
                btn.onClick.AddListener(() => OnTreeNodeClicked(node));
            }
        }

        private bool IsNodeVisible(string path)
        {
            int slash = path.LastIndexOf('/');
            while (slash > 0)
            {
                string parent = path.Substring(0, slash);
                if (!_expandedDirs.Contains(parent))
                    return false;
                slash = parent.LastIndexOf('/');
            }
            return true;
        }

        private void OnTreeNodeClicked(TreeNode node)
        {
            if (node.is_dir)
            {
                if (!_expandedDirs.Add(node.path))
                    _expandedDirs.Remove(node.path);
                RebuildTreeRows();
            }
            else
            {
                _activePath = node.path;
                _isEditMode = false;
                _isDiffView = false;
                _editorInputField.gameObject.SetActive(false);
                _viewerScrollRect.gameObject.SetActive(true);
                RebuildTreeRows();
                UpdateLockUI();
                StartCoroutine(FetchFileContent(node.path));
            }
        }

        private IEnumerator FetchFileContent(string path)
        {
            string url = $"{backendBaseUrl.TrimEnd('/')}/files/content?path={UnityWebRequest.EscapeURL(path)}";
            using (UnityWebRequest req = UnityWebRequest.Get(url))
            {
                yield return req.SendWebRequest();
                if (req.result == UnityWebRequest.Result.Success)
                {
                    _rawContent = ExtractJsonStringField(req.downloadHandler.text, "content");
                    RenderFullDocumentChunked();
                }
            }
        }

        private IEnumerator SaveActiveFile()
        {
            if (string.IsNullOrEmpty(_activePath) || _generatingPaths.Contains(_activePath))
                yield break;

            if (_isEditMode)
                _rawContent = _editorInputField.text;

            string url = $"{backendBaseUrl.TrimEnd('/')}/files/save";
            string body = $"{{\"path\":\"{EscapeJson(_activePath)}\",\"content\":\"{EscapeJson(_rawContent)}\"}}";
            using (UnityWebRequest req = new UnityWebRequest(url, "POST"))
            {
                req.uploadHandler = new UploadHandlerRaw(Encoding.UTF8.GetBytes(body));
                req.downloadHandler = new DownloadHandlerBuffer();
                req.SetRequestHeader("Content-Type", "application/json");
                yield return req.SendWebRequest();
                if (req.result == UnityWebRequest.Result.Success && _lockBadgeText != null)
                {
                    _lockBadgeText.text = "[SAVED TO DISK]";
                }
            }
        }

        private void CreateNodeFromInput(bool isDir)
        {
            string raw = _newNodeInput != null ? _newNodeInput.text.Trim() : "";
            if (string.IsNullOrEmpty(raw)) return;
            _newNodeInput.text = "";
            string fullPath = raw.StartsWith(defaultRoot + "/") ? raw : $"{defaultRoot}/{raw.TrimStart('/')}";
            StartCoroutine(PostCreateNode(fullPath, isDir));
        }

        private IEnumerator PostCreateNode(string path, bool isDir)
        {
            string url = $"{backendBaseUrl.TrimEnd('/')}/files/create";
            string body = $"{{\"path\":\"{EscapeJson(path)}\",\"is_dir\":{(isDir ? "true" : "false")},\"content\":\"\"}}";
            using (UnityWebRequest req = new UnityWebRequest(url, "POST"))
            {
                req.uploadHandler = new UploadHandlerRaw(Encoding.UTF8.GetBytes(body));
                req.downloadHandler = new DownloadHandlerBuffer();
                req.SetRequestHeader("Content-Type", "application/json");
                yield return req.SendWebRequest();
                yield return FetchFileTree();
            }
        }

        private IEnumerator DeleteNode(string path)
        {
            string url = $"{backendBaseUrl.TrimEnd('/')}/files/node?path={UnityWebRequest.EscapeURL(path)}";
            using (UnityWebRequest req = UnityWebRequest.Delete(url))
            {
                yield return req.SendWebRequest();
                if (_activePath == path)
                {
                    _activePath = "";
                    _rawContent = "";
                    SetViewerBlocks(new List<string> { "" });
                    UpdateLockUI();
                }
                yield return FetchFileTree();
            }
        }

        // --- UI & JSON Helpers ---

        private RectTransform CreateBox(Transform parent, string name, Color32 bg, Vector2 aMin, Vector2 aMax, Vector2 oMin, Vector2 oMax)
        {
            var go = new GameObject(name, typeof(RectTransform), typeof(Image), typeof(Outline));
            go.transform.SetParent(parent, false);
            var rt = go.GetComponent<RectTransform>();
            rt.anchorMin = aMin;
            rt.anchorMax = aMax;
            rt.offsetMin = oMin;
            rt.offsetMax = oMax;
            go.GetComponent<Image>().color = bg;
            go.GetComponent<Outline>().effectColor = AriaHudTheme.GoldBorder;
            return rt;
        }

        private TextMeshProUGUI CreateText(Transform parent, string name, float size, FontStyles style, TextAlignmentOptions align, Color32 color)
        {
            var go = new GameObject(name, typeof(RectTransform), typeof(TextMeshProUGUI));
            go.transform.SetParent(parent, false);
            var rt = go.GetComponent<RectTransform>();
            rt.anchorMin = Vector2.zero;
            rt.anchorMax = Vector2.one;
            var tmp = go.GetComponent<TextMeshProUGUI>();
            tmp.fontSize = size;
            tmp.fontStyle = style;
            tmp.alignment = align;
            tmp.color = color;
            return tmp;
        }

        private TMP_InputField CreateInputField(Transform parent, string name, string defaultVal, Vector2 anchor, Vector2 pos, Vector2 size, string placeholder)
        {
            var go = new GameObject(name, typeof(RectTransform), typeof(Image), typeof(TMP_InputField), typeof(Outline));
            go.transform.SetParent(parent, false);
            var rt = go.GetComponent<RectTransform>();
            rt.anchorMin = anchor;
            rt.anchorMax = anchor;
            rt.pivot = new Vector2(0.5f, 1f);
            rt.anchoredPosition = pos;
            rt.sizeDelta = size;
            go.GetComponent<Image>().color = AriaHudTheme.HeaderBg;
            go.GetComponent<Outline>().effectColor = AriaHudTheme.GoldBorderBright;

            var ta = new GameObject("TextArea", typeof(RectTransform), typeof(RectMask2D));
            ta.transform.SetParent(go.transform, false);
            var taRt = ta.GetComponent<RectTransform>();
            taRt.anchorMin = Vector2.zero;
            taRt.anchorMax = Vector2.one;
            taRt.offsetMin = new Vector2(6f, 2f);
            taRt.offsetMax = new Vector2(-6f, -2f);

            var ph = CreateText(ta.transform, "Placeholder", 10f, FontStyles.Italic, TextAlignmentOptions.MidlineLeft, AriaHudTheme.TextWarmMuted);
            ph.text = placeholder;
            var txt = CreateText(ta.transform, "Text", 10.5f, FontStyles.Normal, TextAlignmentOptions.MidlineLeft, AriaHudTheme.TextWarm);

            var input = go.GetComponent<TMP_InputField>();
            input.textViewport = taRt;
            input.textComponent = txt;
            input.placeholder = ph;
            input.text = defaultVal;
            return input;
        }

        private TMP_InputField CreateMultilineEditor(Transform parent, string name)
        {
            var go = new GameObject(name, typeof(RectTransform), typeof(Image), typeof(TMP_InputField));
            go.transform.SetParent(parent, false);
            var rt = go.GetComponent<RectTransform>();
            rt.anchorMin = Vector2.zero;
            rt.anchorMax = Vector2.one;
            rt.offsetMin = new Vector2(10f, 10f);
            rt.offsetMax = new Vector2(-10f, -10f);
            go.GetComponent<Image>().color = AriaHudTheme.PanelBgSolid;

            var ta = new GameObject("TextArea", typeof(RectTransform), typeof(RectMask2D));
            ta.transform.SetParent(go.transform, false);
            var taRt = ta.GetComponent<RectTransform>();
            taRt.anchorMin = Vector2.zero;
            taRt.anchorMax = Vector2.one;

            var txt = CreateText(ta.transform, "Text", 11.5f, FontStyles.Normal, TextAlignmentOptions.TopLeft, AriaHudTheme.TextWarm);
            txt.richText = false;

            var input = go.GetComponent<TMP_InputField>();
            input.lineType = TMP_InputField.LineType.MultiLineNewline;
            input.textViewport = taRt;
            input.textComponent = txt;
            return input;
        }

        private static string EscapeJson(string s)
        {
            return (s ?? "")
                .Replace("\\", "\\\\")
                .Replace("\"", "\\\"")
                .Replace("\r", "\\r")
                .Replace("\n", "\\n")
                .Replace("\t", "\\t");
        }

        private static string ExtractString(string json, int startIdx, string key)
        {
            int k = json.IndexOf($"\"{key}\":", startIdx, StringComparison.Ordinal);
            if (k < 0) return string.Empty;
            int q1 = json.IndexOf('"', k + key.Length + 3);
            if (q1 < 0) return string.Empty;
            int q2 = json.IndexOf('"', q1 + 1);
            return q2 > q1 ? json.Substring(q1 + 1, q2 - q1 - 1) : string.Empty;
        }

        private static bool ExtractBool(string json, int startIdx, string key)
        {
            int k = json.IndexOf($"\"{key}\":", startIdx, StringComparison.Ordinal);
            if (k < 0) return false;
            int subLen = Mathf.Min(15, json.Length - k);
            return json.Substring(k, subLen).Contains("true");
        }

        private static string ExtractJsonStringField(string json, string key)
        {
            int k = json.IndexOf($"\"{key}\":", StringComparison.Ordinal);
            if (k < 0) return string.Empty;
            int q1 = json.IndexOf('"', k + key.Length + 3);
            if (q1 < 0) return string.Empty;
            var sb = new StringBuilder();
            for (int i = q1 + 1; i < json.Length; i++)
            {
                char c = json[i];
                if (c == '\\' && i + 1 < json.Length)
                {
                    char next = json[++i];
                    if (next == 'n') sb.Append('\n');
                    else if (next == 'r') sb.Append('\r');
                    else if (next == 't') sb.Append('\t');
                    else sb.Append(next);
                }
                else if (c == '"') break;
                else sb.Append(c);
            }
            return sb.ToString();
        }
    }
}
