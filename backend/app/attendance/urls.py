
from django.urls import path
from .views import (
    AttendanceSettingsAPIView,
    ShiftListAPIView, ShiftCreateAPIView, ShiftUpdateAPIView, ShiftDeactivateAPIView,
    EmployeeShiftAssignmentListAPIView, EmployeeShiftAssignmentCreateAPIView, EmployeeShiftAssignmentUpdateAPIView,
    EmployeeShiftAssignmentBulkAPIView, EmployeeShiftAssignmentPatternAPIView, EmployeeShiftAssignmentBulkCloseAPIView,
    AttendancePunchAPIView, AttendanceListAPIView, MyAttendanceListAPIView, MyShiftAssignmentListAPIView, AttendanceDetailAPIView, AttendanceBulkMarkAbsentAPIView,
    AttendanceBulkMarkPresentAPIView, AttendanceManualSheetAPIView, AttendanceManualSaveAPIView, AttendanceManualUndoAPIView,
    AttendanceCorrectionCreateAPIView, AttendanceCorrectionListAPIView, AttendanceCorrectionReviewAPIView,
    MyAttendanceCorrectionAPIView, FaceRecognitionAPIView,
    AttendanceDeviceCreateAPIView, AttendanceDeviceListAPIView, AttendanceDeviceUpdateAPIView,
    AttendanceDeviceResetPasswordAPIView, AttendanceDeviceDeactivateAPIView,
    KioskLoginAPIView, KioskPunchAPIView,
    # Batch 68: kiosk offline / device settings / health / group capture
    KioskHeartbeatAPIView, KioskRosterAPIView, KioskSyncAPIView, KioskSettingsAPIView, KioskPunchGroupAPIView,
    AttendanceDeviceSettingsAPIView, KioskSyncListAPIView, KioskSyncDecideAPIView, KioskGroupDetailAPIView,
    AttendanceMissedDayRequestAPIView, AttendanceCorrectionCancelAPIView,
    MyAttendanceMissedDayAPIView,
    AttendanceRegisterListAPIView,
    # Batch 25: shift swap
    ShiftSwapPeerListAPIView, ShiftSwapCreateAPIView, MyShiftSwapListAPIView, ShiftSwapRespondAPIView,
    MyShiftSwapCancelAPIView, ShiftSwapListAPIView, ShiftSwapReviewAPIView, ShiftSwapRevokeAPIView,
)

# ---------------------------------------------------------------------------
# Who calls what:
#   #SU  super admin (platform)        #A  organization admin side
#   #E   employee self-service         #PUB public (no token)   #DEV debug only
#   #KIOSK  attendance device: "Authorization: Device <token>" from kiosk/login
#   perm: <code>  enforced permission code (organization owner always passes;
#                 others need an access role that has the code)
# ---------------------------------------------------------------------------
from .views import MyLateSummaryAPIView, LateSummaryAPIView  # batch 63
from .views import KioskConfigAPIView, KioskUndoAPIView, FaceIndexAPIView  # batch 63
from .views import (  # batch 63
    AttendanceImportInspectAPIView, AttendanceImportPreviewAPIView, AttendanceImportUndoAPIView,
    AttendanceImportProfilesAPIView, AttendanceImportLinkIdsAPIView,
)

urlpatterns = [
    # Settings
    path("settings/", AttendanceSettingsAPIView.as_view()),                                             #A  perm: settings.manage

    # Shifts
    path("shifts/list/", ShiftListAPIView.as_view()),                                                   #A  perm: settings.manage, attendance.view_all, attendance.view_team, attendance.correct (any)
    path("shifts/create/", ShiftCreateAPIView.as_view()),                                               #A  perm: settings.manage
    path("shifts/update/", ShiftUpdateAPIView.as_view()),                                               #A  perm: settings.manage
    path("shifts/deactivate/", ShiftDeactivateAPIView.as_view()),                                       #A  perm: settings.manage

    # Employee shift assignments
    path("shift-assignments/list/", EmployeeShiftAssignmentListAPIView.as_view()),                      #A  perm: settings.manage, attendance.view_all, attendance.view_team, attendance.correct (any)
    path("shift-assignments/create/", EmployeeShiftAssignmentCreateAPIView.as_view()),                  #A  perm: settings.manage
    path("shift-assignments/update/", EmployeeShiftAssignmentUpdateAPIView.as_view()),                  #A  perm: settings.manage

    # Employee shift assignments
    path("shift-assignments/bulk-assign/", EmployeeShiftAssignmentBulkAPIView.as_view()),               #A  perm: settings.manage
    path("shift-assignments/bulk-assign-pattern/", EmployeeShiftAssignmentPatternAPIView.as_view()),    #A  perm: settings.manage
    path("shift-assignments/bulk-close/", EmployeeShiftAssignmentBulkCloseAPIView.as_view()),           #A  perm: settings.manage

    # Attendance
    path("punch/", AttendancePunchAPIView.as_view()),                                                   #E
    path("list/", AttendanceListAPIView.as_view()),                                                     #A  scope: self|team|all (attendance.view_*)
    path("my-late/", MyLateSummaryAPIView.as_view()),  #E  batch 63: my late days this payroll period (free used / left, penalty days)
    path("import/inspect/", AttendanceImportInspectAPIView.as_view()),  #A  perm: attendance.correct  multipart {file} -> headers, sample, guessed matching, profiles
    path("import/preview/", AttendanceImportPreviewAPIView.as_view()),  #A  perm: attendance.correct  multipart {file, profile_id? | shape + mapping, date_order?, match_by?, overwrite?, reason?, save_profile_name?}; confirm with imports/confirm/
    path("import/undo/", AttendanceImportUndoAPIView.as_view()),  #A  perm: attendance.correct  {job_id}
    path("import/profiles/", AttendanceImportProfilesAPIView.as_view()),  #A  perm: attendance.correct  list / save / delete
    path("import/link-ids/", AttendanceImportLinkIdsAPIView.as_view()),  #A  perm: attendance.correct + employee.update  {links: [{device_id, employee_id}]}
    path("late-summary/", LateSummaryAPIView.as_view()),  #A #RM  scope: attendance.view_team | view_all  {employee_id, reference?}
    path("my-attendance/", MyAttendanceListAPIView.as_view()),                                          #E
    path("my-shifts/", MyShiftAssignmentListAPIView.as_view()),                                         #E
    path("detail/", AttendanceDetailAPIView.as_view()),                                                 #E #A  own record, or in team/all scope
    path("register/list/", AttendanceRegisterListAPIView.as_view()),                                    #E #A  employee x date grid; scope: self|team|all (attendance.view_*)
    path("bulk-mark-absent/", AttendanceBulkMarkAbsentAPIView.as_view()),                               #A  perm: attendance.correct  dates up to yesterday

    # Manual attendance (batch 59): in / out from the shift unless given; own attendance never; payroll-locked
    # months refused; leave / holidays / weekly offs kept; punched days kept unless overwrite + reason
    path("bulk-mark-present/", AttendanceBulkMarkPresentAPIView.as_view()),                             #A  perm: attendance.correct  scope team|all  {from_date, to_date, status P|HD, employee_ids? | department_id? | branch_id? | shift_id?, in_time?, out_time?, overwrite?, reason?, preview?}
    path("manual/sheet/", AttendanceManualSheetAPIView.as_view()),                                      #A  perm: attendance.correct  scope team|all  {date, employee_ids? | department_id? | branch_id? | shift_id?, search?}
    path("manual/save/", AttendanceManualSaveAPIView.as_view()),                                        #A  perm: attendance.correct  scope team|all  {date, rows [{employee_id, status P|HD|A, in_time?, out_time?, note?}], overwrite?, reason?, preview?}
    path("manual/undo/", AttendanceManualUndoAPIView.as_view()),                                        #A  perm: attendance.correct  scope team|all  {from_date, to_date, employee_ids? | filters, preview?} MANUAL / BULK days only

    # Corrections
    path("corrections/create/", AttendanceCorrectionCreateAPIView.as_view()),                           #E  own record (attendance.correct for others)
    path("corrections/list/", AttendanceCorrectionListAPIView.as_view()),                               #E #A #RM  scope: self|team|all (attendance.view_*)  | reporting manager: own team (batch 32)
    path("corrections/review/", AttendanceCorrectionReviewAPIView.as_view()),                           #A #RM  perm: attendance.approve_correction  + record in caller's scope, not own  | reporting manager: own team (batch 32)
    path("corrections/missed-day/", AttendanceMissedDayRequestAPIView.as_view()),                      #E  own day with no punches (employee_id: attendance.correct)
    path("corrections/cancel/", AttendanceCorrectionCancelAPIView.as_view()),                           #E  requester withdraws own PENDING request
    path("my-attendance/correct/", MyAttendanceCorrectionAPIView.as_view()),                            #E #DEV
    path("my-attendance/missed-day/", MyAttendanceMissedDayAPIView.as_view()),                          #E #DEV  own day with no punches, applied at once (no approval, no notification)

    # Face Recognize
    path("face-recognition/", FaceRecognitionAPIView.as_view()),                                        #E #DEV

    # Attendance devices (kiosk tablets)
    path("device/create/", AttendanceDeviceCreateAPIView.as_view()),                                    #A  perm: attendance.device_manage
    path("device/list/", AttendanceDeviceListAPIView.as_view()),                                        #A  perm: attendance.device_manage  (shows passwords)
    path("device/update/", AttendanceDeviceUpdateAPIView.as_view()),                                    #A  perm: attendance.device_manage
    path("device/reset-password/", AttendanceDeviceResetPasswordAPIView.as_view()),                     #A  perm: attendance.device_manage  (logs the device out)
    path("device/deactivate/", AttendanceDeviceDeactivateAPIView.as_view()),                            #A  perm: attendance.device_manage  (logs the device out; batch 68: wipe: true = block and wipe)
    path("device/settings/", AttendanceDeviceSettingsAPIView.as_view()),                                #A  perm: attendance.device_manage  batch 68 {device_id, fields?, admin_pin?}
    path("kiosk-sync/list/", KioskSyncListAPIView.as_view()),                                           #A  perm: attendance.correct | attendance.view_all  batch 68 {status?, device_id?, employee_id?, reason?, from_date?, to_date?, page?}
    path("kiosk-sync/decide/", KioskSyncDecideAPIView.as_view()),                                       #A  perm: attendance.correct  batch 68 {ids | id, action APPROVE | REJECT, note?}
    path("kiosk-group/detail/", KioskGroupDetailAPIView.as_view()),                                     #A  perm: attendance.view_all | attendance.correct  batch 68 {group_id}

    # Kiosk (device login, no user)
    path("kiosk/login/", KioskLoginAPIView.as_view()),                                                  #KIOSK  device_code + password -> device token
    path("kiosk/punch/", KioskPunchAPIView.as_view()),                                                  #KIOSK  Authorization: Device <token>
    path("kiosk/config/", KioskConfigAPIView.as_view()),  #KIOSK  batch 63: what the kiosk should do (face-only, liveness, undo, config_version)
    path("kiosk/undo/", KioskUndoAPIView.as_view()),  #KIOSK  batch 63: {undo_token} "Not you?" within undo_seconds
    path("kiosk/heartbeat/", KioskHeartbeatAPIView.as_view()),                                          #KIOSK  batch 68 every 5 min: health in; versions, offline limit, maintenance out
    path("kiosk/roster/", KioskRosterAPIView.as_view()),                                                #KIOSK  batch 68 {since?, model_version?} staff list (changes only)
    path("kiosk/sync/", KioskSyncAPIView.as_view()),                                                    #KIOSK  batch 68 offline punches (50 per call), a result each
    path("kiosk/settings/", KioskSettingsAPIView.as_view()),                                            #KIOSK  batch 68 {pin, fields?} kiosk admin screen (same fields as device/settings/)
    path("kiosk/punch-group/", KioskPunchGroupAPIView.as_view()),                                       #KIOSK  batch 68 group photo / session (multipart)
    path("face-index/", FaceIndexAPIView.as_view()),  #A  perm: settings.manage | attendance.correct  {} state | {action: build, only_missing?}

    # Shift swap (batch 25) — one-date exchange of shifts between two employees
    path("shift-swaps/peers/", ShiftSwapPeerListAPIView.as_view()),                                     #E  colleagues I can swap with on a date
    path("shift-swaps/create/", ShiftSwapCreateAPIView.as_view()),                                      #E
    path("shift-swaps/my/", MyShiftSwapListAPIView.as_view()),                                          #E  sent + received
    path("shift-swaps/respond/", ShiftSwapRespondAPIView.as_view()),                                    #E  colleague accepts / rejects
    path("shift-swaps/cancel/my/", MyShiftSwapCancelAPIView.as_view()),                                 #E  pending only
    path("shift-swaps/list/", ShiftSwapListAPIView.as_view()),                                          #A #RM  scope: self|team|all (attendance.view_*)  | reporting manager: own team (batch 32)
    path("shift-swaps/review/", ShiftSwapReviewAPIView.as_view()),                                      #A #RM  perm: attendance.approve_correction  + both in scope, not own  | reporting manager: own team (batch 32)
    path("shift-swaps/cancel/organization/", ShiftSwapRevokeAPIView.as_view()),                         #A  perm: attendance.approve_correction  + both in scope, not own
]
