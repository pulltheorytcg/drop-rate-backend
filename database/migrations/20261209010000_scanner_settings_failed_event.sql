-- 8 Dec 2026: GET /api/v1/recognition/status answered 422 to every scanner for 19 hours (#1495) and the
-- scanner silently ran on its defaults. The scanner now records that it could not load its settings:
-- event SETTINGS_FAILED, reason http_4xx / http_5xx / network. Nothing else about the table changes.

alter table tcg.scanner_client_events drop constraint if exists scanner_client_events_event_check;
alter table tcg.scanner_client_events add constraint scanner_client_events_event_check check (event in (
  'CAMERA_STARTED','CAMERA_STOPPED','CAMERA_NO_FRAMES','CAMERA_FRAMES_RESUMED','THUMB_BLANK','SETTINGS_FAILED'));

alter table tcg.scanner_client_events drop constraint if exists scanner_client_events_reason_check;
alter table tcg.scanner_client_events add constraint scanner_client_events_reason_check check (reason is null or reason in (
  'page_hidden','track_ended','permission','error','closed','user','reopen','http_4xx','http_5xx','network'));
