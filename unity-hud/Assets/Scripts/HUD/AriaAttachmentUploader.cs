using System;
using System.Collections;
using System.Collections.Generic;
using System.IO;
using System.Linq;
using TMPro;
using UnityEngine;
using UnityEngine.Networking;
using UnityEngine.UI;

namespace ARIA.HUD
{
    public class AriaAttachmentUploader : MonoBehaviour
    {
        [Header("References")]
        [SerializeField] private AriaHudPanelsBuilder panelsBuilder;
        [SerializeField] private RectTransform promptInputRect;
        [SerializeField] private TMP_InputField promptInput;

        [Header("Backend & Default Paths")]
        [SerializeField] private string uploadUrl = "http://localhost:8001/files/upload";
        [SerializeField] private string customWorkspacePath = ""; // Optional: e.g. @"C:\ai-platform\workspace"

        // Matches your exact HUD color palette
        private static readonly Color32 ModalBackdrop = new Color32(5, 3, 2, 190);
        private static readonly Color32 PanelBg = new Color32(13, 9, 5, 245);
        private static readonly Color32 HeaderBg = new Color32(26, 17, 8, 250);
        private static readonly Color32 RowBg = new Color32(20, 13, 6, 220);
        private static readonly Color32 GoldPrimary = new Color32(232, 155, 60, 255);
        private static readonly Color32 GoldBorder = new Color32(168, 100, 32, 210);
        private static readonly Color32 TextWarm = new Color32(245, 214, 168, 255);
        private static readonly Color32 DirTint = new Color32(140, 210, 255, 255);

        private static readonly HashSet<string> AllowedExtensions = new HashSet<string>(StringComparer.OrdinalIgnoreCase)
        {
            ".png", ".jpg", ".jpeg", ".webp", ".gif",
            ".pdf", ".txt", ".md", ".csv", ".json", ".py", ".cs", ".yaml", ".yml", ".log", ".sql", ".xml",".html", ".htm"
        };

        public string PendingFileName { get; private set; }
        public string PendingSavedPath { get; private set; }
        public string PendingKind { get; private set; }
        public string PendingExtractedText { get; private set; }
        public string PendingImageDataUrl { get; private set; }
        public bool HasPendingAttachment => !string.IsNullOrEmpty(PendingFileName);

        private GameObject _badgeContainer;
        private TextMeshProUGUI _attachmentBadgeText;

        private GameObject _browserModal;
        private TextMeshProUGUI _currentPathText;
        private RectTransform _fileListContent;
        private string _currentDirectory;

        [Serializable]
        private class UploadResponse
        {
            public string filename;
            public string saved_path;
            public string mime_type;
            public int size_bytes;
            public string kind;
            public string extracted_text;
            public string image_data_url;
        }

        private void Start()
        {
            if (panelsBuilder == null) panelsBuilder = GetComponent<AriaHudPanelsBuilder>();
            _currentDirectory = GetInitialDirectory();

            BuildUploadTriggerAndPill();
            BuildCustomFileBrowserModal();
        }

        private string GetInitialDirectory()
        {
            if (!string.IsNullOrEmpty(customWorkspacePath) && Directory.Exists(customWorkspacePath))
                return customWorkspacePath;

            string desktop = Environment.GetFolderPath(Environment.SpecialFolder.Desktop);
            return Directory.Exists(desktop) ? desktop : Directory.GetCurrentDirectory();
        }

        private void BuildUploadTriggerAndPill()
        {
            Transform parent = promptInputRect != null ? promptInputRect.parent : transform;

            float btnWidth = 88f;
            float gap = 8f;
            Vector2 btnAnchorMin = new Vector2(0f, 0f);
            Vector2 btnAnchorMax = new Vector2(0f, 0f);
            Vector2 btnPivot = new Vector2(0f, 0f);
            Vector2 btnPos = new Vector2(36f, 24f);
            float btnHeight = 36f;

            if (promptInputRect != null)
            {
                // 1. Shorten PromptInput from the left by (btnWidth + gap) so they sit side-by-side cleanly
                Vector2 origOffsetMin = promptInputRect.offsetMin;
                Vector2 origOffsetMax = promptInputRect.offsetMax;
                Vector2 origSize = promptInputRect.sizeDelta;
                Vector2 origPos = promptInputRect.anchoredPosition;

                btnAnchorMin = promptInputRect.anchorMin;
                btnAnchorMax = promptInputRect.anchorMax;
                btnPivot = promptInputRect.pivot;

                bool isStretchedHorizontally = !Mathf.Approximately(promptInputRect.anchorMin.x, promptInputRect.anchorMax.x);
                if (isStretchedHorizontally)
                {
                    // Stretch-anchored input bar (like your bottom bar): shift left edge inward and place [+ FILE] in the freed slot
                    btnPos = new Vector2(origOffsetMin.x, origOffsetMin.y);
                    btnHeight = promptInputRect.rect.height > 10f ? promptInputRect.rect.height : 36f;
                    promptInputRect.offsetMin = new Vector2(origOffsetMin.x + btnWidth + gap, origOffsetMin.y);
                }
                else
                {
                    // Fixed-width centered input bar: shrink width and shift right slightly
                    btnHeight = origSize.y > 10f ? origSize.y : 36f;
                    float leftEdge = origPos.x - (origSize.x * promptInputRect.pivot.x);
                    btnPos = new Vector2(leftEdge, origPos.y);
                    promptInputRect.sizeDelta = new Vector2(origSize.x - (btnWidth + gap), origSize.y);
                    promptInputRect.anchoredPosition = new Vector2(origPos.x + (btnWidth + gap) * 0.5f, origPos.y);
                }
            }

            Button attachBtn = panelsBuilder.CreateButton(
                parent,
                "AttachFileBtn",
                "[+ FILE]",
                new Vector2(0f, 0f),
                btnPos,
                new Vector2(btnWidth, btnHeight)
            );
            var attachRt = attachBtn.GetComponent<RectTransform>();
            attachRt.anchorMin = new Vector2(0f, 0f);
            attachRt.anchorMax = new Vector2(0f, 0f);
            attachRt.pivot = new Vector2(0f, 0f);
            attachRt.anchoredPosition = btnPos;
            attachRt.sizeDelta = new Vector2(btnWidth, btnHeight);
            attachBtn.onClick.AddListener(OpenCustomBrowser);


            // Amber/Gold Attachment Pill centered directly above PromptInput
            _badgeContainer = new GameObject("AttachmentPill", typeof(RectTransform), typeof(Image), typeof(Outline));
            _badgeContainer.transform.SetParent(parent, false);
            var rt = _badgeContainer.GetComponent<RectTransform>();
            rt.anchorMin = new Vector2(0.5f, 0f);
            rt.anchorMax = new Vector2(0.5f, 0f);
            rt.pivot = new Vector2(0.5f, 0f);
            rt.anchoredPosition = new Vector2(0f, 72f);
            rt.sizeDelta = new Vector2(540f, 28f);
            _badgeContainer.GetComponent<Image>().color = HeaderBg;
            var ol = _badgeContainer.GetComponent<Outline>();
            ol.effectColor = GoldBorder;
            ol.effectDistance = new Vector2(1f, -1f);

            var txtGo = new GameObject("BadgeText", typeof(RectTransform), typeof(TextMeshProUGUI));
            txtGo.transform.SetParent(_badgeContainer.transform, false);
            var tRt = txtGo.GetComponent<RectTransform>();
            tRt.anchorMin = Vector2.zero;
            tRt.anchorMax = Vector2.one;
            tRt.offsetMin = new Vector2(10f, 0f);
            tRt.offsetMax = new Vector2(-36f, 0f);
            _attachmentBadgeText = txtGo.GetComponent<TextMeshProUGUI>();
            _attachmentBadgeText.fontSize = 11.5f;
            _attachmentBadgeText.alignment = TextAlignmentOptions.MidlineLeft;
            _attachmentBadgeText.color = GoldPrimary;

            Button clearBtn = panelsBuilder.CreateButton(
                _badgeContainer.transform,
                "ClearAttachmentBtn",
                "[X]",
                new Vector2(1f, 0.5f),
                new Vector2(-4f, 0f),
                new Vector2(26f, 20f)
            );
            clearBtn.GetComponent<RectTransform>().pivot = new Vector2(1f, 0.5f);
            clearBtn.onClick.AddListener(ClearAttachment);

            _badgeContainer.SetActive(false);
        }

        private void BuildCustomFileBrowserModal()
        {
            // Full-screen dim backdrop so clicks outside don't accidentally swipe the 3D room
            _browserModal = new GameObject("AriaFileBrowserModal", typeof(RectTransform), typeof(Image));
            _browserModal.transform.SetParent(transform, false);
            var bgRt = _browserModal.GetComponent<RectTransform>();
            bgRt.anchorMin = Vector2.zero;
            bgRt.anchorMax = Vector2.one;
            bgRt.offsetMin = Vector2.zero;
            bgRt.offsetMax = Vector2.zero;
            _browserModal.GetComponent<Image>().color = ModalBackdrop;

            // Main Modal Window (740 x 520)
            var winGo = new GameObject("BrowserWindow", typeof(RectTransform), typeof(Image), typeof(Outline));
            winGo.transform.SetParent(_browserModal.transform, false);
            var winRt = winGo.GetComponent<RectTransform>();
            winRt.anchorMin = new Vector2(0.5f, 0.5f);
            winRt.anchorMax = new Vector2(0.5f, 0.5f);
            winRt.pivot = new Vector2(0.5f, 0.5f);
            winRt.anchoredPosition = Vector2.zero;
            winRt.sizeDelta = new Vector2(740f, 520f);
            winGo.GetComponent<Image>().color = PanelBg;
            var winOl = winGo.GetComponent<Outline>();
            winOl.effectColor = GoldBorder;
            winOl.effectDistance = new Vector2(1.5f, -1.5f);

            // Header Bar
            var headerGo = new GameObject("Header", typeof(RectTransform), typeof(Image));
            headerGo.transform.SetParent(winGo.transform, false);
            var hRt = headerGo.GetComponent<RectTransform>();
            hRt.anchorMin = new Vector2(0f, 1f);
            hRt.anchorMax = new Vector2(1f, 1f);
            hRt.pivot = new Vector2(0.5f, 1f);
            hRt.anchoredPosition = Vector2.zero;
            hRt.sizeDelta = new Vector2(0f, 34f);
            headerGo.GetComponent<Image>().color = HeaderBg;

            var titleGo = new GameObject("Title", typeof(RectTransform), typeof(TextMeshProUGUI));
            titleGo.transform.SetParent(headerGo.transform, false);
            var tRt = titleGo.GetComponent<RectTransform>();
            tRt.anchorMin = Vector2.zero;
            tRt.anchorMax = Vector2.one;
            tRt.offsetMin = new Vector2(14f, 0f);
            tRt.offsetMax = new Vector2(-44f, 0f);
            var titleTmp = titleGo.GetComponent<TextMeshProUGUI>();
            titleTmp.fontSize = 13f;
            titleTmp.fontStyle = FontStyles.Bold;
            titleTmp.alignment = TextAlignmentOptions.MidlineLeft;
            titleTmp.color = GoldPrimary;
            titleTmp.text = "ARCHIVE // SELECT IMAGE OR DOCUMENT";

            Button closeBtn = panelsBuilder.CreateButton(headerGo.transform, "CloseBtn", "[X]",
                new Vector2(1f, 0.5f), new Vector2(-6f, 0f), new Vector2(30f, 24f));
            closeBtn.GetComponent<RectTransform>().pivot = new Vector2(1f, 0.5f);
            closeBtn.onClick.AddListener(CloseCustomBrowser);

            // Quick-Jump Shortcut Row
            AddShortcutButton(winGo.transform, "DESKTOP", 14f,
                () => NavigateTo(Environment.GetFolderPath(Environment.SpecialFolder.Desktop)));
            AddShortcutButton(winGo.transform, "DOCUMENTS", 132f,
                () => NavigateTo(Environment.GetFolderPath(Environment.SpecialFolder.MyDocuments)));
            AddShortcutButton(winGo.transform, "DOWNLOADS", 250f,
                () => NavigateTo(Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.UserProfile), "Downloads")));
            AddShortcutButton(winGo.transform, "PICTURES", 368f,
                () => NavigateTo(Environment.GetFolderPath(Environment.SpecialFolder.MyPictures)));

            if (!string.IsNullOrEmpty(customWorkspacePath))
            {
                AddShortcutButton(winGo.transform, "WORKSPACE", 486f, () => NavigateTo(customWorkspacePath));
            }

            Button upBtn = panelsBuilder.CreateButton(winGo.transform, "UpDirBtn", "[..] UP",
                new Vector2(1f, 1f), new Vector2(-14f, -42f), new Vector2(90f, 26f));
            upBtn.GetComponent<RectTransform>().pivot = new Vector2(1f, 1f);
            upBtn.onClick.AddListener(NavigateUp);

            // Current Path Readout Bar
            var pathGo = new GameObject("CurrentPathText", typeof(RectTransform), typeof(TextMeshProUGUI));
            pathGo.transform.SetParent(winGo.transform, false);
            var pRt = pathGo.GetComponent<RectTransform>();
            pRt.anchorMin = new Vector2(0f, 1f);
            pRt.anchorMax = new Vector2(1f, 1f);
            pRt.pivot = new Vector2(0.5f, 1f);
            pRt.anchoredPosition = new Vector2(0f, -74f);
            pRt.sizeDelta = new Vector2(-28f, 22f);
            _currentPathText = pathGo.GetComponent<TextMeshProUGUI>();
            _currentPathText.fontSize = 11f;
            _currentPathText.color = TextWarm;
            _currentPathText.alignment = TextAlignmentOptions.MidlineLeft;
            _currentPathText.overflowMode = TextOverflowModes.Ellipsis;
            _currentPathText.textWrappingMode = TextWrappingModes.NoWrap;

            // Scrollable File & Folder List
            panelsBuilder.CreateScrollArea(winGo.transform, new Vector2(14f, 14f), new Vector2(-14f, -102f), out _fileListContent);

            _browserModal.SetActive(false);
        }

        private void AddShortcutButton(Transform parent, string label, float xPos, UnityEngine.Events.UnityAction onClick)
        {
            Button btn = panelsBuilder.CreateButton(parent, $"Shortcut_{label}", label,
                new Vector2(0f, 1f), new Vector2(xPos, -42f), new Vector2(110f, 26f));
            btn.GetComponent<RectTransform>().pivot = new Vector2(0f, 1f);
            btn.onClick.AddListener(onClick);
        }

        public void OpenCustomBrowser()
        {
            if (_browserModal == null) return;
            _browserModal.SetActive(true);
            _browserModal.transform.SetAsLastSibling();
            NavigateTo(_currentDirectory);
        }

        public void CloseCustomBrowser()
        {
            if (_browserModal != null) _browserModal.SetActive(false);
        }

        private void NavigateUp()
        {
            try
            {
                DirectoryInfo parent = Directory.GetParent(_currentDirectory);
                if (parent != null && parent.Exists)
                {
                    NavigateTo(parent.FullName);
                }
            }
            catch (Exception ex)
            {
                Debug.LogWarning($"[ARIA Browser] Cannot navigate up: {ex.Message}");
            }
        }

        private void NavigateTo(string targetPath)
        {
            if (string.IsNullOrEmpty(targetPath) || !Directory.Exists(targetPath)) return;
            _currentDirectory = targetPath;
            if (_currentPathText != null) _currentPathText.text = $"PATH // {_currentDirectory}";

            foreach (Transform child in _fileListContent)
            {
                Destroy(child.gameObject);
            }

            try
            {
                // 1. Subdirectories first
                var dirs = Directory.GetDirectories(_currentDirectory)
                    .Select(d => new DirectoryInfo(d))
                    .Where(d => (d.Attributes & FileAttributes.Hidden) == 0)
                    .OrderBy(d => d.Name);

                foreach (var dir in dirs)
                {
                    string capturedPath = dir.FullName;
                    CreateFileRow($"[DIR]  {dir.Name}", "FOLDER", DirTint, () => NavigateTo(capturedPath));
                }

                // 2. Supported Images & Documents
                var files = Directory.GetFiles(_currentDirectory)
                    .Select(f => new FileInfo(f))
                    .Where(f => (f.Attributes & FileAttributes.Hidden) == 0 && AllowedExtensions.Contains(f.Extension))
                    .OrderBy(f => f.Name);

                foreach (var file in files)
                {
                    string capturedFile = file.FullName;
                    string sizeLabel = file.Length >= 1024 * 1024
                        ? $"{file.Length / (1024f * 1024f):F1} MB"
                        : $"{Mathf.Max(1, file.Length / 1024)} KB";

                    CreateFileRow($"[FILE] {file.Name}", sizeLabel, TextWarm, () =>
                    {
                        CloseCustomBrowser();
                        StartCoroutine(UploadFileCoroutine(capturedFile));
                    });
                }
            }
            catch (Exception ex)
            {
                CreateFileRow($"ACCESS DENIED: {ex.Message}", "", new Color32(255, 107, 74, 255), null);
            }
        }

        private void CreateFileRow(string primaryLabel, string rightMeta, Color32 labelColor, UnityEngine.Events.UnityAction onClick)
        {
            var rowGo = new GameObject("FileRow", typeof(RectTransform), typeof(Image), typeof(Button), typeof(LayoutElement));
            rowGo.transform.SetParent(_fileListContent, false);
            rowGo.GetComponent<Image>().color = RowBg;

            var le = rowGo.GetComponent<LayoutElement>();
            le.minHeight = 30f;
            le.preferredHeight = 30f;

            var nameGo = new GameObject("Name", typeof(RectTransform), typeof(TextMeshProUGUI));
            nameGo.transform.SetParent(rowGo.transform, false);
            var nRt = nameGo.GetComponent<RectTransform>();
            nRt.anchorMin = Vector2.zero;
            nRt.anchorMax = Vector2.one;
            nRt.offsetMin = new Vector2(12f, 0f);
            nRt.offsetMax = new Vector2(-95f, 0f);
            var nTmp = nameGo.GetComponent<TextMeshProUGUI>();
            nTmp.fontSize = 12f;
            nTmp.color = labelColor;
            nTmp.alignment = TextAlignmentOptions.MidlineLeft;
            nTmp.overflowMode = TextOverflowModes.Ellipsis;
            nTmp.textWrappingMode = TextWrappingModes.NoWrap;
            nTmp.text = primaryLabel;

            var metaGo = new GameObject("Meta", typeof(RectTransform), typeof(TextMeshProUGUI));
            metaGo.transform.SetParent(rowGo.transform, false);
            var mRt = metaGo.GetComponent<RectTransform>();
            mRt.anchorMin = new Vector2(1f, 0f);
            mRt.anchorMax = new Vector2(1f, 1f);
            mRt.pivot = new Vector2(1f, 0.5f);
            mRt.anchoredPosition = new Vector2(-12f, 0f);
            mRt.sizeDelta = new Vector2(80f, 0f);
            var mTmp = metaGo.GetComponent<TextMeshProUGUI>();
            mTmp.fontSize = 11f;
            mTmp.color = GoldPrimary;
            mTmp.alignment = TextAlignmentOptions.MidlineRight;
            mTmp.text = rightMeta;

            if (onClick != null)
            {
                rowGo.GetComponent<Button>().onClick.AddListener(onClick);
            }
        }

        private IEnumerator UploadFileCoroutine(string filePath)
        {
            string fileName = Path.GetFileName(filePath);
            ShowBadge($"UPLOADING: {fileName}...");

            byte[] fileBytes = File.ReadAllBytes(filePath);
            WWWForm form = new WWWForm();
            form.AddBinaryData("file", fileBytes, fileName);

            using (UnityWebRequest req = UnityWebRequest.Post(uploadUrl, form))
            {
                req.timeout = 15;
                yield return req.SendWebRequest();

                if (req.result == UnityWebRequest.Result.Success)
                {
                    UploadResponse resp = JsonUtility.FromJson<UploadResponse>(req.downloadHandler.text);
                    PendingFileName = resp.filename;
                    PendingSavedPath = resp.saved_path;
                    PendingKind = resp.kind;
                    PendingExtractedText = resp.extracted_text;
                    PendingImageDataUrl = resp.image_data_url;

                    ShowBadge($"ATTACHED [{resp.kind.ToUpper()}]: {resp.filename} ({Mathf.Max(1, resp.size_bytes / 1024)} KB)");
                }
                else
                {
                    ShowBadge($"<color=#FF6B4A>UPLOAD FAILED:</color> {req.error}");
                }
            }
        }

        public void ClearAttachment()
        {
            PendingFileName = null;
            PendingSavedPath = null;
            PendingKind = null;
            PendingExtractedText = null;
            PendingImageDataUrl = null;
            if (_badgeContainer != null) _badgeContainer.SetActive(false);
        }

        private void ShowBadge(string text)
        {
            if (_badgeContainer != null) _badgeContainer.SetActive(true);
            if (_attachmentBadgeText != null) _attachmentBadgeText.text = text;
        }
    }
}
