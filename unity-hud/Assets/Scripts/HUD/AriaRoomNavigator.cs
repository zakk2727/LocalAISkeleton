using System;
using TMPro;
using UnityEngine;
using UnityEngine.EventSystems;
using UnityEngine.InputSystem;

namespace ARIA.HUD
{
    public class AriaRoomNavigator : MonoBehaviour
    {
        public enum RoomStation
        {
            FrontCore = 0,       // 0 deg: Main Chat & Sub-Agents
            RightDashboards = 1, // +90 deg: Stack & GPU Dashboards
            RearReserve = 2,     // 180 deg: Rear Wall
            LeftAdmin = 3        // -90 (270) deg: Admin Console
        }

        [Header("References")]
        [SerializeField] private TMP_InputField promptInput;
        [SerializeField] private TextMeshProUGUI stationIndicatorText;
        [SerializeField] private AriaHudPanelsBuilder panelsBuilder;

        [Header("Swipe & Snap Tuning")]
        [SerializeField] private float dragSensitivity = 0.22f;
        [SerializeField] private float snapSmoothTime = 0.16f;
        [SerializeField] private float swipeVelocityThreshold = 180f;

        [Header("Core Orb Depth Placement")]
        [SerializeField] private Transform coreOrbTransform;
        [SerializeField] private float orbBackgroundDistance = 8.5f; // Greater than stationRadius (~5.5f) so orb stays behind canvases

        public RoomStation CurrentStation { get; private set; } = RoomStation.FrontCore;
        public event Action<RoomStation> OnStationChanged;

        private float _currentYaw;
        private float _targetYaw;
        private float _yawVelocity;
        private bool _isDragging;
        private float _lastPointerX;
        private float _dragDeltaVelocity;

        private void Start()
        {
            if (coreOrbTransform == null)
            {
                var vis = FindFirstObjectByType<AriaCoreVisualizer>();
                if (vis != null) coreOrbTransform = vis.transform;
            }
        }

        private void Update()
        {
            HandleKeyboardShortcuts();
            HandlePointerSwipe();

            if (!_isDragging)
            {
                _currentYaw = Mathf.SmoothDampAngle(_currentYaw, _targetYaw, ref _yawVelocity, snapSmoothTime);
            }

            transform.localRotation = Quaternion.Euler(0f, _currentYaw, 0f);
            UpdateWallVisibility();
            if (coreOrbTransform != null)
            {
                coreOrbTransform.position = transform.position + transform.forward * orbBackgroundDistance;
            }
        }

        private void UpdateWallVisibility()
        {
            if (panelsBuilder == null) return;

            SetWallActiveByAngle(panelsBuilder.FrontStationRoot, 0f);
            SetWallActiveByAngle(panelsBuilder.RightDashboardsRoot, 90f);
            SetWallActiveByAngle(panelsBuilder.RearReserveRoot, 180f);
            SetWallActiveByAngle(panelsBuilder.LeftAdminRoot, -90f);
        }

        private void SetWallActiveByAngle(RectTransform wall, float wallYaw)
        {
            if (wall == null) return;

            if (!wall.gameObject.activeSelf)
                wall.gameObject.SetActive(true);

            float delta = Mathf.Abs(Mathf.DeltaAngle(_currentYaw, wallYaw));
            bool shouldBeActive = delta < 15f;

            if (wall.TryGetComponent<CanvasGroup>(out var cg))
            {
                cg.alpha = shouldBeActive ? 1f : 0f;
                cg.blocksRaycasts = shouldBeActive;
                cg.interactable = shouldBeActive;
            }
        }

        private void HandleKeyboardShortcuts()
        {
            if (Keyboard.current == null) return;
            if (promptInput != null && promptInput.isFocused) return;

            if (Keyboard.current.qKey.wasPressedThisFrame || Keyboard.current.leftArrowKey.wasPressedThisFrame)
                StepStation(-1);
            else if (Keyboard.current.eKey.wasPressedThisFrame || Keyboard.current.rightArrowKey.wasPressedThisFrame)
                StepStation(1);
        }

        private void HandlePointerSwipe()
        {
            if (Pointer.current == null) return;

            var press = Pointer.current.press;
            float pointerX = Pointer.current.position.ReadValue().x;

            if (press.wasPressedThisFrame)
            {
                // Ignore drags that start directly on interactive UI controls (scrollbars, dropdowns, buttons)
                if (EventSystem.current != null && EventSystem.current.IsPointerOverGameObject())
                    return;

                _isDragging = true;
                _lastPointerX = pointerX;
                _dragDeltaVelocity = 0f;
            }
            else if (_isDragging && press.isPressed)
            {
                float deltaX = pointerX - _lastPointerX;
                _lastPointerX = pointerX;

                // Dragging finger/mouse left rotates camera right (+Y yaw)
                float yawDelta = -deltaX * dragSensitivity;
                _currentYaw += yawDelta;
                _dragDeltaVelocity = yawDelta / Mathf.Max(Time.deltaTime, 0.001f);
            }
            else if (_isDragging && press.wasReleasedThisFrame)
            {
                _isDragging = false;
                SnapToNearestStation(_dragDeltaVelocity);
            }
        }

        public void StepStation(int direction)
        {
            int nextIndex = ((int)CurrentStation + direction + 4) % 4;
            GoToStation((RoomStation)nextIndex);
        }

        public void GoToStation(RoomStation station)
        {
            CurrentStation = station;
            _targetYaw = (int)station * 90f;
            UpdateStationLabel();
            OnStationChanged?.Invoke(station);
        }

        private void SnapToNearestStation(float releaseVelocity)
        {
            float projectedYaw = _currentYaw;
            if (Mathf.Abs(releaseVelocity) > swipeVelocityThreshold)
            {
                projectedYaw += Mathf.Sign(releaseVelocity) * 45f;
            }

            int sector = Mathf.RoundToInt(projectedYaw / 90f);
            int normalizedIndex = ((sector % 4) + 4) % 4;
            GoToStation((RoomStation)normalizedIndex);
        }

        private void UpdateStationLabel()
        {
            // if (stationIndicatorText == null) return;
            // stationIndicatorText.text = CurrentStation switch
            // {
            //     RoomStation.FrontCore => "SECTOR 01 // CORE INTERFACE",
            //     RoomStation.RightDashboards => "SECTOR 02 // STACK TELEMETRY",
            //     RoomStation.RearReserve => "SECTOR 03 // AUXILIARY BAY",
            //     RoomStation.LeftAdmin => "SECTOR 04 // ADMIN CONSOLE",
            //     _ => "SECTOR 01"
            // };
        }
    }
}
