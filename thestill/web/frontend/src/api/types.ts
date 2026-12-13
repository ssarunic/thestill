// API Response Types

// Failure type (used in Episode and other types)
export type FailureType = 'transient' | 'fatal'

export interface DashboardStats {
  status: string
  timestamp: string
  podcasts_tracked: number
  episodes_total: number
  episodes_processed: number
  episodes_pending: number
  storage_path: string
  audio_files_count: number
  transcripts_available: number
  // Spec #66 — entity-branch health. Optional: older servers omit it.
  entity_extraction?: {
    available: boolean
    skipped_unavailable: number
  }
  pipeline: {
    discovered: number
    downloaded: number
    downsampled: number
    transcribed: number
    cleaned: number
    summarized: number
  }
}

interface NarrationLatestSummary {
  narration_id: string
  briefing_id: string | null
  generated_at: string | null
  mode: 'narrated' | 'fallback' | null
  fallback_reason: string | null
  target_duration_seconds: number | null
  actual_duration_seconds: number | null
  latency_ms: number | null
}

// Spec #95 — Layer A product analytics (admin). Mirrors
// thestill/models/analytics.py; served by GET /api/dashboard/analytics.
export type AnalyticsRange = '7d' | '28d' | '90d'

interface AnalyticsStepStat {
  key: string
  label: string  // the server owns step names (thestill/models/analytics.py STEPS)
  horizon_hours: number
  eligible: number
  reached: number
  pct: number | null
  median_hours: number | null
}

interface AnalyticsActivationGroup {
  source: string
  signups: number
  steps: AnalyticsStepStat[]
}

interface AnalyticsCohortCell {
  week: number
  eligible: number
  active: number
  pct: number | null
}

// Spec #103 — what readers read (content popularity).
export interface AnalyticsPodcastStat {
  podcast_id: string
  slug: string
  title: string
  category: string | null  // top-level name; null = uncategorised
  followers: number
  new_follows: number
  follower_readers: number
  readers: number
  readers_previous: number
  listeners: number
  completions: number
  public_views: number  // signed-out views of its show and episode pages
  change: string  // server-formatted: +n, −n, 0, new or —
}

interface AnalyticsEpisodeStat {
  episode_id: string
  slug: string
  title: string
  podcast_slug: string
  podcast_title: string
  published_at: string | null
  imported: boolean
  readers: number
  listeners: number
  completions: number
  public_views: number
}

interface AnalyticsCategoryStat {
  category: string
  shows: number
  shows_read: number
  followers: number
  readers: number
  readers_previous: number
  public_views: number
  change: string
}

interface AnalyticsContentReport {
  podcasts: AnalyticsPodcastStat[]  // union of the top N by readers and by followers
  episodes: AnalyticsEpisodeStat[]
  categories: AnalyticsCategoryStat[]
  notes: string[]
}

// Spec #111 — the Scorecard. Activation and week-4 retention points are
// signup weeks; engagement and weekly return points are activity weeks.
export interface AnalyticsMetricPoint {
  week_start: string // Monday
  eligible: number
  reached: number
  pct: number | null
}

export interface AnalyticsMetricSeries {
  key: string
  label: string
  readers: 'new' | 'existing'
  definition: string
  points: AnalyticsMetricPoint[] // oldest first
}

export interface AnalyticsGuardrail {
  key: string
  label: string
  layer: 'A' | 'B' // B: read in PostHog, value is null
  value: number | null
  detail: string
}

export interface AnalyticsScorecard {
  metrics: AnalyticsMetricSeries[]
  guardrails: AnalyticsGuardrail[]
  opted_out: number
  connector_days_since: string | null
  notes: string[]
}

export interface AnalyticsReport {
  generated_at: string
  range: AnalyticsRange
  window: { start: string; end: string; days: number }
  scorecard: AnalyticsScorecard
  signups: {
    total: number
    by_source: Record<string, number>
    days: { day: string; total: number; by_source: Record<string, number> }[]
  }
  activation: { overall: AnalyticsActivationGroup; by_source: AnalyticsActivationGroup[] }
  cohorts: {
    weeks: number[]
    rows: { week_start: string; size: number; cells: AnalyticsCohortCell[] }[]
  }
  engagement: {
    active_users: number
    reads: number
    reads_per_active_user_per_week: number | null
    briefings_generated: number
    briefings_opened: number
    opened_ratio: number | null
    follows: number
    follows_per_active_user: number | null
  }
  content: AnalyticsContentReport
  notes: string[]
}

export type AnalyticsResponse =
  | { status: string; timestamp: string; available: false }
  | ({ status: string; timestamp: string; available: true } & AnalyticsReport)

export interface NarrationDashboardStats {
  status: string
  timestamp: string
  total_runs: number
  fallback_count: number
  fallback_rate: number
  avg_actual_duration_seconds: number | null
  avg_target_duration_seconds: number | null
  avg_latency_ms: number | null
  latest: NarrationLatestSummary | null
}

export interface ActivityItem {
  episode_id: string
  episode_title: string
  episode_slug: string
  podcast_title: string
  podcast_id: string
  podcast_slug: string
  action: string
  timestamp: string
  pub_date: string | null
  duration: number | null  // Duration in seconds
  duration_formatted: string | null  // Human-readable duration (e.g., '1:08:01')
  episode_image_url: string | null  // Episode-specific artwork
  podcast_image_url: string | null  // Podcast artwork (fallback)
}

export interface ActivityResponse {
  status: string
  timestamp: string
  items: ActivityItem[]
  count: number
  total: number
  offset: number
  limit: number
  has_more: boolean
  next_offset: number | null
}

export interface PodcastSummary {
  index: number
  title: string
  description: string  // Original description (may contain HTML)
  description_text: string  // Plain text version for display
  rss_url: string
  slug: string
  image_url: string | null
  last_processed: string | null
  episodes_count: number
  episodes_processed: number
  // THES-146: New metadata fields
  author?: string | null
  explicit?: boolean | null
  show_type?: string | null  // 'episodic' or 'serial'
  website_url?: string | null
  is_complete?: boolean
  copyright?: string | null
}

export interface PodcastsResponse {
  status: string
  timestamp: string
  podcasts: PodcastSummary[]
  count: number
  total: number
  offset: number
  limit: number
  has_more: boolean
  next_offset: number | null
}

interface PodcastDetail {
  id: string
  index: number
  title: string
  description: string
  rss_url: string
  slug: string
  image_url: string | null
  // Category metadata (Apple Podcasts taxonomy)
  primary_category: string | null
  primary_subcategory: string | null
  secondary_category: string | null
  secondary_subcategory: string | null
  last_processed: string | null
  episodes_count: number
  episodes_processed: number
  is_following: boolean
  // Spec #74 — true while an open-triggered (or scheduled) feed refresh is
  // queued or running; the detail page polls until it settles.
  refresh_pending?: boolean
  // THES-146: New metadata fields
  author?: string | null
  explicit?: boolean | null
  show_type?: string | null  // 'episodic' or 'serial'
  website_url?: string | null
  is_complete?: boolean
  copyright?: string | null
  // Chart-sourced store links (spec #73 follow-up). Null unless the podcast
  // was imported from / matched against a Top Podcasts chart entry.
  apple_url?: string | null
  youtube_url?: string | null
  // Spec #87 — Spotify show link the publisher put in the feed; never chart-sourced.
  spotify_url?: string | null
}

export interface PodcastDetailResponse {
  status: string
  timestamp: string
  podcast: PodcastDetail
}

// ============================================================================
// Spec #61 §4 — Playback-asset manifest
// ============================================================================

// One rendition of an episode's media. `timeline_offset` maps logical
// (transcript) time t to asset time t + offset — the same convention the
// karaoke word payload's `playback_time_offset_seconds` already uses, but
// carried per-asset because renditions of the "same" content drift.
interface PlaybackAsset {
  url: string
  mime_type?: string | null
  duration?: number | null
  timeline_offset?: number
  width?: number | null
  height?: number | null
}

// Spec #62 — episode-level YouTube link (from a `video/youtube`
// <podcast:alternateEnclosure>). Deliberately NOT a PlaybackAsset: the
// iframe engine is built from `video_id` (no fetchable url), and there is
// no `timeline_offset` — a static offset cannot model YouTube's dynamic
// ad insertion, so seeks onto this rendition are best-effort by design.
interface YoutubeAsset {
  video_id: string
  watch_url: string
  title?: string | null
}

// One episode, multiple renditions, one logical playback session. Audio-only
// episodes emit `kind: 'audio'` with the existing URL; RSS video-enclosure
// episodes emit a `video` asset plus poster. `youtube` is an opt-in
// rendition (spec #62) — `kind` ignores it, it is never the default engine.
// `captions_url` is reserved (spec #61 open item — WebVTT derived from the
// cleaned transcript).
export interface PlaybackManifest {
  kind: 'audio' | 'video'
  audio?: PlaybackAsset | null
  video?: PlaybackAsset | null
  youtube?: YoutubeAsset | null
  poster_url?: string | null
  captions_url?: string | null
}

export interface Episode {
  id: string
  podcast_index: number
  podcast_slug: string
  episode_index: number
  title: string
  slug: string
  description: string  // Plain text description (for CLI, LLM prompts)
  description_html?: string  // HTML description with links (for web UI)
  pub_date: string | null
  audio_url: string
  playback?: PlaybackManifest | null  // Spec #61 §4 playback-asset manifest
  duration: number | null  // Duration in seconds
  duration_formatted: string | null  // Human-readable duration (e.g., '1:08:01')
  external_id: string
  state: 'discovered' | 'downloaded' | 'downsampled' | 'transcribed' | 'cleaned' | 'summarized'
  transcript_available: boolean
  summary_available: boolean
  image_url: string | null  // Episode-specific artwork
  summary_preview: string | null  // Preview text from summary (The Gist section)
  // THES-146: New metadata fields
  explicit?: boolean | null
  episode_type?: string | null  // 'full', 'trailer', or 'bonus'
  episode_number?: number | null
  season_number?: number | null
  // Failure info (optional - only present when episode has failed)
  is_failed?: boolean
  failed_at_stage?: string | null
  failure_reason?: string | null
  failure_type?: FailureType | null
  failed_at?: string | null
}

export interface EpisodesResponse {
  status: string
  timestamp: string
  episodes: Episode[]
  count: number
  total: number
  offset: number
  limit: number
  has_more: boolean
  next_offset: number | null
}

export type PlatformLinkPlatform = 'apple' | 'spotify' | 'youtube'

export interface PlatformLink {
  platform: PlatformLinkPlatform
  url: string
}

export interface EpisodeDetail {
  id: string
  podcast_id: string
  podcast_slug: string
  podcast_title: string
  // Spec #76 §3.6 — show facts and provenance for the Information list.
  podcast_author: string | null
  podcast_language: string | null
  // Spec #117 — the header's Follow: the caller follows this show, and the
  // show can be followed (not the synthetic parent of bare audio imports).
  podcast_is_following: boolean
  podcast_followable: boolean
  origin: 'feed' | 'import'
  import_kind: ImportKind | null
  // Spec #87 — this episode's page on other platforms (resolved links only).
  platform_links?: PlatformLink[]
  title: string
  description: string  // Plain text description (for CLI, LLM prompts)
  description_html?: string  // HTML description with links (for web UI)
  slug: string
  pub_date: string | null
  audio_url: string
  playback?: PlaybackManifest | null  // Spec #61 §4 playback-asset manifest
  duration: number | null  // Duration in seconds
  duration_formatted: string | null  // Human-readable duration (e.g., '1:08:01')
  external_id: string
  state: string
  has_transcript: boolean
  has_summary: boolean
  image_url: string | null  // Episode-specific artwork
  podcast_image_url: string | null  // Fallback: podcast artwork
  // THES-146: New metadata fields
  explicit?: boolean | null
  episode_type?: string | null  // 'full', 'trailer', or 'bonus'
  episode_number?: number | null
  season_number?: number | null
  website_url?: string | null
  // Failure info
  is_failed?: boolean
  failed_at_stage?: string | null
  failure_reason?: string | null
  failure_type?: FailureType | null
  failed_at?: string | null
}

export interface EpisodeDetailResponse {
  status: string
  timestamp: string
  episode: EpisodeDetail
  // Spec #90 — the caller's listening progress, null when never played.
  listening?: ListeningSummary | null
}

// ---------------------------------------------------------------------------
// Spec #90 — listening progress. Positions are on the logical (transcript)
// timeline; timestamps are server time.
// ---------------------------------------------------------------------------
export interface ListeningSummary {
  position_seconds: number
  duration_seconds: number | null
  completed_at: string | null
  updated_at: string
}

export type ListeningEvent =
  | 'tick'
  | 'pause'
  | 'seek'
  | 'ended'
  | 'stop'
  | 'mark_played'
  | 'mark_unplayed'

export interface ProgressBody {
  event: ListeningEvent
  position_seconds: number
  duration_seconds: number | null
  session_id: string
  seq: number
}

export interface ProgressAck {
  accepted: boolean
  completed: boolean
  // The stored row after the write (the winner when rejected).
  listening: ListeningSummary | null
}

// The episode fields needed to start or restore playback — a subset of
// EpisodeDetail under the same keys.
interface TrackEpisode {
  id: string
  slug: string
  title: string
  podcast_id: string
  podcast_slug: string
  podcast_title: string
  audio_url: string
  image_url: string | null
  podcast_image_url: string | null
  duration: number | null
  playback?: PlaybackManifest | null
}

export interface ResumableItem {
  listening: ListeningSummary
  episode: TrackEpisode
}

export type TranscriptType = 'cleaned' | 'raw'

// Segmented-cleanup types (spec #18 Phase D). Mirror the Pydantic
// models in thestill/models/annotated_transcript.py. Keep the field
// list in lock-step with the Python side — they are the contract the
// SegmentedTranscriptViewer renders from.
export type SegmentKind = 'content' | 'filler' | 'ad_break' | 'music' | 'intro' | 'outro'

export interface WordSpan {
  start_segment_id: number
  start_word_index: number
  end_segment_id: number
  end_word_index: number
}

export interface AnnotatedSegment {
  id: number
  start: number
  end: number
  speaker: string | null
  text: string
  kind: SegmentKind
  sponsor: string | null
  source_segment_ids: number[]
  source_word_span: WordSpan | null
  user_segment_id: string | null
  metadata: Record<string, unknown>
}

interface CleaningProvenance {
  provider: string
  model: string
  prompt_version: string
  language: string
  temperature: number
  cleaned_at: string
}

export interface AnnotatedTranscriptDump {
  episode_id: string
  segments: AnnotatedSegment[]
  playback_time_offset_seconds: number
  algorithm_version: string
  // Duration of the audio file that was transcribed. Compared against
  // the live audio element's duration to detect DAI-induced drift.
  // `null` for legacy transcripts cleaned before we recorded this.
  transcript_source_duration_s: number | null
  // Spec #116 — the sync track the reader may use to correct drifted
  // timestamps: fetch `.../sync-track/{generation}`. `null` (or absent on
  // older payloads) when the episode has none that matches this transcript.
  sync_track_generation?: string | null
  // Provenance of the LLM cleaning run (provider, model, prompt
  // revision). `null` for sidecars written before provenance recording.
  cleaning: CleaningProvenance | null
}

// ---------------------------------------------------------------------------
// Spec #38 — karaoke wipe word-level timestamps
// ---------------------------------------------------------------------------
//
// Short field names mirror the backend Pydantic DTOs (``WordTimestamp``) —
// chosen to keep a 10k-word episode's payload around 100–150 KB gzipped.
// The hook layer transforms ``segments`` into ``Map<segment_id, WordTimestamp[]>``
// so the viewer doesn't repeat the work per render.

export interface WordTimestamp {
  w: string
  s: number
  e: number
}

interface SegmentWords {
  segment_id: number
  words: WordTimestamp[]
}

export interface TranscriptWordsResponse {
  status: string
  timestamp: string
  episode_id: string
  playback_time_offset_seconds: number
  segments: SegmentWords[]
}

// Pre-indexed view the karaoke driver consumes. ``offset`` is the
// ``playback_time_offset_seconds`` to add to each word's ``s``/``e`` before
// comparing to the audio element's ``currentTime``.
export interface KaraokeWordsByEpisode {
  episodeId: string
  offset: number
  wordsBySegmentId: Map<number, WordTimestamp[]>
}

export interface SummaryCitation {
  id: string
  raw_label: string
  cited_playback_s: number
  target_playback_s?: number | null
  segment_id_hint?: number | null
  source_segment_ids: number[]
  resolved: boolean
}

/** Spec #114: a quote a reader can share from the transcript (one that is
 * already public), with its short link id and the turn it comes from. */
export interface QuoteShareItem {
  id: string
  segment_id: number
  text: string
  start_seconds: number
  speaker: string
  /** The quote's bullet in the summary: its citation id when it has one,
   * and the words as the summary wrote them. They put the share button on
   * that bullet. */
  cite_id?: string | null
  quote?: string
}

export interface ContentResponse {
  status: string
  timestamp: string
  episode_id: string
  episode_title: string
  // Spec #69 Phase 6.3 — for transcripts, ``content`` is the empty string
  // whenever ``segments`` is present (the reader renders from segments and
  // never reads the markdown; shipping both doubled the payload). Summary
  // responses always carry the markdown here.
  content: string
  available: boolean
  citations?: SummaryCitation[] | null
  // Summary-only language metadata (spec #58). Transcript responses omit it.
  language?: string
  podcast_language?: string
  canonical_language?: string
  available_languages?: string[]
  transcript_type?: TranscriptType  // 'cleaned' or 'raw', undefined if not available
  // Present iff the segmented-cleanup JSON sidecar exists for this
  // episode. Absence means "no segmented output to render" — the
  // frontend falls back to the classic ``content`` Markdown.
  segments?: AnnotatedTranscriptDump
}

// Commands API Types
export interface RefreshRequest {
  podcast_id?: string
  max_episodes?: number
  dry_run?: boolean
}

export interface RefreshResponse {
  status: string
  message: string
  task_type: string
}

export interface RefreshTaskStatus {
  task_type: string
  status: 'none' | 'pending' | 'running' | 'completed' | 'failed'
  started_at: string | null
  completed_at: string | null
  progress: number
  message: string
  result: {
    total_episodes: number
    podcasts_refreshed: number
    dry_run: boolean
    episodes_by_podcast: Array<{
      podcast: string
      new_episodes: number
    }>
    podcast_filter?: string
  } | null
  error: string | null
}

// Add Podcast API Types
// Spec #95 usage event: where in the app a follow was made. The server maps
// anything else to ``other``.
export type FollowSource =
  | 'episode_page'
  | 'episode_pending_follow'
  | 'show_page'
  | 'pending_follow'
  | 'top_podcasts'
  | 'add_podcast'
  | 'import_dialog'

export interface AddPodcastRequest {
  url: string
  source?: FollowSource
}

export interface AddPodcastResponse {
  status: string
  message: string
  task_type: string
  /** Poll ``/commands/add/status?task_id=`` with this for this add's outcome. */
  task_id?: string | null
}

export interface AddPodcastTaskStatus {
  task_type: string
  task_id?: string | null
  status: 'none' | 'pending' | 'running' | 'completed' | 'failed'
  started_at: string | null
  completed_at: string | null
  progress: number
  message: string
  result: {
    podcast_title: string
    podcast_id: string
    rss_url: string
    episodes_count: number
    /** False when the add worked but the follow itself did not. */
    is_following?: boolean
  } | null
  error: string | null
}

// Top Podcasts API Types
export interface TopPodcast {
  rank: number
  name: string
  artist: string | null
  rss_url: string
  apple_url: string | null
  youtube_url: string | null
  category: string | null
  source_genre: string | null
  is_following: boolean
  // Slug of the local ``podcasts`` row when this chart entry has already
  // been imported. ``null`` means the podcast must be lazy-imported via
  // POST /api/podcasts/resolve before the detail page can render.
  podcast_slug: string | null
  // Artwork URL surfaced from the local ``podcasts`` row (stored from the
  // RSS feed at import time). ``null`` for chart-only entries; the UI
  // falls back to a placeholder.
  image_url: string | null
}

// Resolve API Types (lazy-import path used by Top Podcasts)
export interface ResolvePodcastRequest {
  url: string
}

export interface ResolvePodcastResponse {
  status: string
  timestamp: string
  podcast_slug: string
  podcast_id: string
  is_new: boolean
}

export interface TopPodcastsResponse {
  status: string
  timestamp: string
  region: string
  available_regions: string[]
  // Distinct category names present in the resolved region's chart. Not
  // affected by ``q`` or ``category`` filters — drives the category picker
  // without an extra round-trip.
  available_categories: string[]
  user_region: string | null
  count: number
  top_podcasts: TopPodcast[]
}

// Pipeline Task Types (Queue-based)
// Full mirror of the backend ``TaskStage`` enum (thestill/core/queue_manager.py):
// the user chain (download → summarize), the spec #28/#46/#47 entity branch
// (extract-entities → … → enrich-entities), and the spec #48 podcast-scoped
// producer (refresh-feed).
export type PipelineStage =
  | 'download'
  | 'downsample'
  | 'transcribe'
  | 'clean'
  | 'summarize'
  | 'extract-entities'
  | 'resolve-entities'
  | 'reindex'
  | 'rebuild-cooccurrences'
  | 'compute-related'
  | 'enrich-entities'
  | 'refresh-feed'
type PipelineTaskStatus = 'pending' | 'processing' | 'completed' | 'failed'

// Extended pipeline task status to include new states
export type ExtendedPipelineTaskStatus =
  | PipelineTaskStatus
  | 'retry_scheduled'
  | 'dead'

interface PipelineTaskMetadata {
  run_full_pipeline?: boolean
  target_state?: string
  initiated_at?: string
  initiated_by?: string
  /** Spec #106 — set on every task of a reprocess run. */
  reprocess?: {
    from_stage: ReprocessFromStage
    refresh_episode_facts: boolean
    requested_by: string | null
    requested_at: string
  }
}

export interface PipelineTaskRequest {
  podcast_slug: string
  episode_slug: string
}

export interface PipelineTaskResponse {
  task_id: string
  status: string
  message: string
  stage: PipelineStage
  episode_id: string
  episode_title: string
}

// Named (spec #68) so the reader can own one task query and pass the rows to
// PipelineActionButton and EntityBranchProgress as props.
export interface EpisodeTask {
  id: string
  episode_id: string
  stage: PipelineStage
  status: PipelineTaskStatus | ExtendedPipelineTaskStatus
  priority: number
  error_message: string | null
  created_at: string | null
  updated_at: string | null
  started_at: string | null
  completed_at: string | null
  retry_count: number
  max_retries: number
  next_retry_at: string | null
  error_type: 'transient' | 'fatal' | null
  last_error: string | null
  metadata: PipelineTaskMetadata | null
}

export interface EpisodeTasksResponse {
  episode_id: string
  tasks: EpisodeTask[]
}

// Episode Browser Types
export type EpisodeState = 'discovered' | 'downloaded' | 'downsampled' | 'transcribed' | 'cleaned' | 'summarized'

export interface EpisodeWithPodcast extends Episode {
  podcast_title: string
  podcast_image_url: string | null  // Fallback: podcast artwork (use image_url first)
}

export interface AllEpisodesResponse {
  status: string
  timestamp: string
  episodes: EpisodeWithPodcast[]
  count: number
  total: number
  offset: number
  limit: number
  has_more: boolean
  next_offset: number | null
}

export interface EpisodeFilters {
  search?: string
  podcast_slug?: string
  state?: EpisodeState
  date_from?: string
  date_to?: string
  sort_by?: 'pub_date' | 'title' | 'updated_at'
  sort_order?: 'asc' | 'desc'
}

interface BulkProcessTaskInfo {
  episode_id: string
  task_id: string
  stage: PipelineStage
}

export interface BulkProcessResponse {
  status: string
  queued: number
  skipped: number
  tasks: BulkProcessTaskInfo[]
}

// ============================================================================
// Dead Letter Queue (DLQ) Types
// ============================================================================

export interface DLQTask {
  task_id: string
  episode_id: string
  episode_title: string
  episode_slug: string
  podcast_title: string
  podcast_slug: string
  stage: PipelineStage
  error_message: string | null
  error_type: 'transient' | 'fatal' | null
  retry_count: number
  max_retries: number
  created_at: string | null
  completed_at: string | null
}

export interface DLQListResponse {
  status: string
  tasks: DLQTask[]
  count: number
}

// Spec #28 Phase 3.2 — DLQ filter to keep entity-branch failures from
// drowning the user-facing critical path in the queue viewer.
export type DLQBranchFilter = 'all' | 'user' | 'entity' | 'feed'

export interface DLQActionResponse {
  status: string
  message: string
  task_id: string
  new_status: string
}

export interface DLQBulkRetryResponse {
  status: string
  retried: number
  skipped: number
  task_ids: string[]
}

// ============================================================================
// Queue Viewer Types
// ============================================================================

export interface QueuedTaskWithContext {
  task_id: string
  episode_id: string
  episode_title: string
  episode_slug: string
  podcast_title: string
  podcast_slug: string
  stage: PipelineStage
  status: string // 'pending' | 'processing' | 'completed' | 'retry_scheduled'
  priority: number
  // Time tracking
  created_at: string | null
  started_at: string | null
  completed_at: string | null
  time_in_queue_seconds: number | null
  processing_time_seconds: number | null
  wait_time_seconds: number | null // Time from created to started (for completed)
  // Episode metadata
  duration_seconds: number | null
  duration_formatted: string | null
  // Retry info
  retry_count: number
  next_retry_at: string | null
}

export interface StageWorkerStatus {
  stage: PipelineStage
  active: number // Currently processing
  capacity: number // Max parallel jobs for this stage
  pending: number // Tasks waiting for this stage
  retry_scheduled: number // Tasks in backoff for this stage
  total_duration_seconds?: number | null // Summed episode length queued for this stage (pending + processing)
}

export interface QueueTasksResponse {
  status: string
  timestamp: string
  worker_running: boolean
  // Per-stage worker pools (pipeline order)
  stages: StageWorkerStatus[]
  processing_tasks: QueuedTaskWithContext[]
  pending_tasks: QueuedTaskWithContext[]
  retry_scheduled_tasks: QueuedTaskWithContext[]
  completed_tasks: QueuedTaskWithContext[]
  pending_count: number
  processing_count: number
  retry_scheduled_count: number
  completed_shown: number
}

export interface BumpTaskResponse {
  status: string
  task_id: string
  message: string
}

export interface CancelTaskResponse {
  status: string
  task_id: string
  message: string
}

// ============================================================================
// Episode Failure Types
// ============================================================================

export interface EpisodeRetryResponse {
  status: string
  message: string
  episode_id: string
  task_id: string | null
  stage: string | null
}

/** Spec #106 — the stages an admin can reprocess an episode from. */
export type ReprocessFromStage = 'transcribe' | 'clean' | 'summarize' | 'entities'

export interface EpisodeReprocessRequest {
  from_stage: ReprocessFromStage
  refresh_episode_facts?: boolean
}

export interface EpisodeReprocessResponse {
  status: string
  message: string
  episode_id: string
  task_id: string
  from_stage: ReprocessFromStage
  starting_stage: PipelineStage
}

// ============================================================================
// Full Pipeline Types
// ============================================================================

export interface RunPipelineRequest {
  podcast_slug: string
  episode_slug: string
  target_state?: string // defaults to 'summarized'
}

export interface RunPipelineResponse {
  task_id: string
  status: string
  message: string
  starting_stage: PipelineStage
  target_state: string
  episode_id: string
  episode_title: string
}

export interface CancelPipelineResponse {
  status: string
  message: string
  episode_id: string
  cancelled_tasks: number
}

// ============================================================================
// Narration Types (spec #33, keyed by briefing since digest retirement)
// ============================================================================

type NarrationMode = 'narrated' | 'fallback'

export interface NarrationSummary {
  narration_id: string
  slug: string
  target_duration_seconds: number | null
  actual_duration_seconds: number | null
  mode: NarrationMode | null
  fallback_reason: string | null
  generated_at: string | null
  schema_version: string | null
  script_path: string
  markdown_path: string | null
}

export interface NarrateBriefingRequest {
  target_duration?: number | string
  slug?: string
}

export interface NarrateBriefingResponse {
  status: string
  timestamp: string
  narration_id: string
  briefing_id: string
  slug: string
  mode: NarrationMode
  target_duration_seconds: number
  actual_duration_seconds: number
  quote_count: number
  fallback_reason: string | null
  script_path: string | null
  markdown_path: string | null
}

export interface NarrationDetail {
  status: string
  timestamp: string
  id: string
  script: Record<string, unknown>
  markdown: string | null
}

// ============================================================================
// Spec #28 §4 — Search types (corpus + quick typeahead)
// ============================================================================

type SearchMode = 'lexical' | 'semantic' | 'hybrid'

export interface SearchResult {
  episode_id: string
  podcast_id: string
  // Slugs are populated by the API layer (api_search.py); they may be
  // null for legacy episode rows that pre-date the slug migration.
  // `web_url` / `episode_url` (absolute) are the episode page at the hit,
  // for MCP and API callers; the web client builds routes from the slugs.
  podcast_slug: string | null
  episode_slug: string | null
  podcast_title: string
  episode_title: string
  published_at: string | null
  start_ms: number
  end_ms: number
  speaker: string | null
  quote: string
  score: number
  match_type: string
  deeplink: string
  web_url: string | null
  episode_url?: string | null
  // Spec #28 §4.2 — populated so the search results page can play the
  // matching quote inline through the FloatingPlayer instead of
  // navigating to the episode page.
  audio_url?: string | null
  image_url?: string | null
  duration?: number | null
}

export interface SearchResponse {
  query: string
  mode: SearchMode
  total: number
  results: SearchResult[]
  // Only when the request set `per_episode`: episode_id → chunks in that
  // episode that match the query literally. Episodes found only
  // semantically are absent.
  match_counts?: Record<string, number> | null
}

export interface CorpusSearchOptions {
  mode?: SearchMode
  limit?: number
  podcast_id?: string
  date_from?: string
  date_to?: string
  has_entity?: string[]
  // Only this episode's moments (an expanded result card).
  episode_id?: string
  // At most this many hits per episode, so one episode can't flood the
  // results; also asks for `match_counts`.
  per_episode?: number
}

// Spec #28 §5.2 — "Related episodes" rail. The backend averages the
// source episode's chunk embeddings into a centroid and returns the
// nearest distinct episodes (source excluded). Slugs are always
// present (rows without them are dropped server-side), so cards are
// always deep-linkable.
export interface RelatedEpisode {
  episode_id: string
  podcast_id: string
  podcast_slug: string
  episode_slug: string
  podcast_title: string
  episode_title: string
  published_at: string | null
  image_url: string | null
  score: number
}

export interface RelatedEpisodesResponse {
  episode_id: string
  episodes: RelatedEpisode[]
}

// Quick search (⌘K typeahead) — pinned to lexical server-side, never
// silently upgraded. Items are discriminated by `kind` so the
// CommandBar can render mixed groups uniformly.

export interface QuickEpisodeItem {
  kind: 'episode'
  episode_id: string
  podcast_id: string
  podcast_slug: string
  episode_slug: string
  title: string
  podcast_title: string
  pub_date: string | null
  image_url: string | null
}

export interface QuickEntityItem {
  kind: 'entity'
  entity_type: 'person' | 'company' | 'product' | 'topic'
  id: string
  name: string
  matched_alias: string | null
  mention_count: number
  role: 'guest' | 'host' | 'recurring' | null
  role_episode_count: number
}

export interface QuickQuoteItem {
  kind: 'quote'
  episode_id: string
  podcast_id: string
  podcast_slug: string
  episode_slug: string
  podcast_title: string
  episode_title: string
  speaker: string | null
  quote: string
  start_ms: number
  end_ms: number
  score: number
  // Spec #28 §4.1 — populated so the ⌘K command bar can seek the
  // FloatingPlayer inline when a quote row is selected, instead of
  // closing the bar and navigating to the episode page.
  audio_url?: string | null
  image_url?: string | null
  duration?: number | null
}

export type QuickSearchItem = QuickEpisodeItem | QuickEntityItem | QuickQuoteItem

type QuickGroupType = 'episode' | 'person' | 'company' | 'topic' | 'quote'

export interface QuickGroup {
  type: QuickGroupType
  label: string
  items: QuickSearchItem[]
}

export interface QuickSearchResponse {
  query: string
  took_ms: number
  groups: QuickGroup[]
  see_all_url: string
}

export interface QuickSearchOptions {
  limit_per_group?: number
  podcast_id?: string
  podcast_slug?: string
  date_from?: string
  date_to?: string
  has_entity?: string[]
}

// ---------------------------------------------------------------------------
// Spec #28 §5.2 — episode-page entity UX
// ---------------------------------------------------------------------------

export type EntityType = 'person' | 'company' | 'product' | 'topic'
export type SpeakerKind = 'host' | 'guest' | 'recurring' | 'unknown'

interface EntityRef {
  id: string
  type: EntityType
  canonical_name: string
  wikidata_qid: string | null
  // Spec #76 §3.5 — not populated by the index today; the People row
  // renders it when a later index change supplies one.
  image_url?: string | null
}

export interface MentionLite {
  id: number
  entity_id: string
  segment_id: number
  start_ms: number
  end_ms: number
  speaker: string | null
  role: string | null
  surface_form: string
  quote_excerpt: string
  confidence: number
  sentiment: number | null
}

export interface EpisodeEntity {
  entity: EntityRef
  mention_count: number
  first_mention_ms: number
  speaker_kind: SpeakerKind
  // On this episode (a guest, or a host / recurring voice with a segment
  // of their own), not merely the show's host being talked about. Absent
  // from a payload cached before the field existed.
  takes_part?: boolean
  // Spec #28 §5.2 — composite relevance score; see backend
  // ``_compute_salience``. Used to sort the rail; the frontend can
  // also use it to filter very-low-salience entries.
  salience: number
  mentions: MentionLite[]
}

export interface EpisodeEntitiesResponse {
  episode_id: string
  podcast_id: string
  entities: EpisodeEntity[]
}

interface EntityCooccurrenceRef {
  entity: EntityRef
  episode_count: number
  last_seen_at: string | null
}

export interface EntityCitationRow {
  episode_id: string
  podcast_id: string
  podcast_slug: string | null
  episode_slug: string | null
  podcast_title: string
  episode_title: string
  published_at: string | null
  start_ms: number
  end_ms: number
  speaker: string | null
  quote: string
  surface_form: string
  // Spec #28 §5.1 — present so the entity page can hand them straight
  // to the FloatingPlayer without a second round-trip. Optional because
  // older API responses (or episodes whose audio_url was never set)
  // shouldn't blank the row.
  audio_url?: string | null
  image_url?: string | null
  duration?: number | null
}

// Every moment an entity comes up in one episode, in episode order — the
// entity page's "Show all N mentions".
export interface EntityEpisodeMentionsResponse {
  episode_id: string
  mentions: EntityCitationRow[]
}

export interface HostedPodcastRef {
  podcast_id: string
  podcast_slug: string | null
  podcast_title: string
  episode_count: number
}

export interface GuestEpisodeRef {
  episode_id: string
  episode_slug: string | null
  episode_title: string
  podcast_id: string
  podcast_slug: string | null
  podcast_title: string
  published_at: string | null
}

// Spec #45 Tier 0 — Wikidata/Wikipedia enrichment surfaced on the entity page.
interface EntityFact {
  label: string
  value: string
  url?: string | null
}

interface EntityAffiliation {
  qid?: string | null
  label: string
  relation: string
  entity_id?: string | null
  entity_type?: EntityType | null
}

interface EntityEnrichment {
  image_url?: string | null
  image_attribution?: string | null
  image_license?: string | null
  headline?: string | null
  wikipedia_extract?: string | null
  wikipedia_url?: string | null
  facts: EntityFact[]
  affiliations: EntityAffiliation[]
}

interface MostDiscussedRef {
  podcast_id: string
  podcast_slug: string | null
  podcast_title: string
  mention_count: number
}

export interface EntitySummaryResponse {
  entity: EntityRef
  aliases: string[]
  description: string | null
  mention_count: number
  cooccurring: EntityCooccurrenceRef[]
  // Grouped by episode: the newest episodes that mention the entity, each
  // with its first few moments, newest episode first.
  recent_mentions: EntityCitationRow[]
  // episode_id → that episode's moments (one per transcript segment), so a
  // card showing two of them can say "109 mentions". Older responses omit it.
  recent_mention_counts?: Record<string, number>
  hosts_podcasts: HostedPodcastRef[]
  recurring_podcasts: HostedPodcastRef[]
  guest_episodes: GuestEpisodeRef[]
  // Spec #45 — optional; older responses / un-enriched entities omit these.
  most_discussed_on?: MostDiscussedRef[]
  enrichment?: EntityEnrichment | null
}

// ============================================================================
// Inbox API
// ============================================================================
//
// Four write paths fill the inbox:
//   - follow_new:  an episode the user follows just published.
//   - follow_seed: a few recent episodes pulled in when the user follows.
//   - import:      the user pasted a link (spec #31).
//   - ad_hoc:      "Send to my inbox" on an episode page (spec #88).
// Delivery is immutable: a row's delivered_at never changes (spec #88).
// State is per-user; two users following the same podcast keep independent
// state on the same episode.

type InboxSource = 'follow_new' | 'follow_seed' | 'ad_hoc' | 'import'
export type InboxState = 'unread' | 'read' | 'saved' | 'dismissed'

export interface InboxEntry {
  id: string
  user_id: string
  episode_id: string
  source: InboxSource
  state: InboxState
  delivered_at: string  // ISO-8601
  state_changed_at: string | null
}

// Minimal podcast subset rendered alongside each inbox row.
interface InboxPodcastSummary {
  id: string
  title: string
  slug: string
  image_url: string | null
}

// Composed read view: an inbox row + the episode + minimal podcast info.
export interface InboxItem {
  entry: InboxEntry
  episode: Episode
  podcast: InboxPodcastSummary
  // Spec #90 — the user's listening progress, null when never played.
  listening?: ListeningSummary | null
}

export interface InboxListResponse {
  status: string
  timestamp: string
  items: InboxItem[]
  count: number
  // Cursor for the next page — pass back as ``before=`` to fetch older rows.
  next_before: string | null
}

// Spec #88 — GET /api/inbox/{episode_id}: null when never delivered.
export interface InboxEntryResponse {
  status: string
  timestamp: string
  entry: InboxEntry | null
}

// Spec #88 — POST /api/inbox/{episode_id}: 201 created, 200 existing row.
export interface SendToInboxResponse {
  status: string
  timestamp: string
  entry: InboxEntry
  created: boolean
}

// Spec #88 "Arriving soon": followed podcasts' in-flight episodes that are
// not inbox rows yet. No read state; read-only. ``active_stage`` /
// ``active_status`` are the current download→summarize task: the real
// progress, since ``episode.state`` lags when Dalston skips the download.
export interface ArrivingItem {
  episode: Episode
  podcast: InboxPodcastSummary
  active_stage?: PipelineStage | null
  active_status?: ExtendedPipelineTaskStatus | null
}

export interface ArrivingResponse {
  status: string
  timestamp: string
  items: ArrivingItem[]
  count: number
  total: number
}

export interface InboxStateResponse {
  status: string
  timestamp: string
  entry: InboxEntry
}

// View-driven read tracking. ``marked`` is false when the episode has no
// inbox row for this user or the row already left ``unread`` — both are
// normal, not errors.
export interface InboxMarkReadResponse {
  status: string
  timestamp: string
  marked: boolean
}

// Per-user briefings (spec #36)
// ============================================================================
//
// A briefing is a recurring readout of the inbox subset the user hasn't
// acted on yet. The window covered is ``[cursor_from, cursor_to)``;
// ``script_path`` and ``audio_path`` are NULL when rendering hasn't run
// yet (rare in practice — production wires a renderer in).

export interface Briefing {
  id: string
  user_id: string
  cursor_from: string  // ISO-8601
  cursor_to: string    // ISO-8601
  episode_count: number
  script_path: string | null
  audio_path: string | null
  created_at: string
  listened_at: string | null
  // Spec #95 — first time the owner opened it.
  opened_at: string | null
}

export interface BriefingResponse extends Briefing {
  status: string
  timestamp: string
  narrations: NarrationSummary[]
  // Spec #84: present when the scheduler owns generation — when the next
  // edition is due. Absent on the lazy path.
  next_run_at?: string | null
  // ``/latest`` only: the edition before this one, and a preview of the
  // next. Building the next edition reports here instead of replacing
  // the current one.
  previous?: Briefing | null
  upcoming?: BriefingUpcoming
}

export interface BriefingUpcoming {
  next_run_at: string | null
  new_episode_count: number
  pending_count: number
  // Set while the readiness gate holds a cut for in-flight episodes.
  deadline: string | null
}

// Spec #55: a lazy latest request can be accepted but deferred while the
// followed-podcast pipeline drains. The same endpoint returns either shape.
interface BriefingPendingResponse {
  status: string
  timestamp: string
  briefing_pending: {
    pending_count: number
    deadline: string
  }
}

export type LatestBriefingResponse = BriefingResponse | BriefingPendingResponse

// Paginated briefing history (GET /api/briefings), newest first.
export interface BriefingsListResponse {
  status: string
  timestamp: string
  briefings: Briefing[]
  count: number
  total: number
  offset: number
  limit: number
  has_more: boolean
  next_offset: number | null
}

// The episodes a briefing covers, grouped by podcast in delivery order
// (GET /api/briefings/{id}/episodes). The structured counterpart of the
// text-only script: the briefing page renders artwork cards from this.
export interface BriefingEpisode {
  id: string
  title: string
  slug: string
  pub_date: string | null
  duration: number | null  // seconds
  duration_formatted: string | null
  image_url: string | null  // Episode artwork; fall back to the podcast's
  summary_available: boolean
  summary_preview: string | null  // The Gist, one or two sentences
}

export interface BriefingPodcastGroup {
  id: string
  title: string
  slug: string
  image_url: string | null
  episodes: BriefingEpisode[]
}

export interface BriefingEpisodesResponse {
  status: string
  timestamp: string
  briefing_id: string
  podcasts: BriefingPodcastGroup[]
  episode_count: number
}

export interface BriefingScriptResponse {
  status: string
  timestamp: string
  markdown: string
}

// Briefing schedule (spec #50): when (hour_local in timezone) and how often
// (frequency, weekday for weekly) the user's briefing is auto-generated.
export type BriefingFrequency = 'daily' | 'weekly'

interface BriefingSchedule {
  frequency: BriefingFrequency
  hour_local: number
  weekday: number | null // 0=Mon … 6=Sun; set iff weekly
  timezone: string // IANA name
  enabled: boolean
  email_enabled: boolean // spec #51 — email the briefing when the slot fires
  next_run_at: string | null // UTC; null while disabled
  updated_at: string
}

export interface BriefingScheduleResponse extends BriefingSchedule {
  status: string
  timestamp: string
}

export interface BriefingScheduleUpdate {
  frequency: BriefingFrequency
  hour_local: number
  weekday?: number | null
  timezone: string
  enabled: boolean
  email_enabled?: boolean // spec #51; 422 when the server has no EMAIL_PROVIDER
}

// ============================================================================
// Imports (spec #31) — POST /api/imports
// ============================================================================

export type ImportKind = 'bare_audio' | 'youtube' | 'apple_episode' | 'rss_episode' | 'spotify_episode'

export interface ImportRequest {
  url: string
}

// Parent podcast surfaced for the post-import "Follow this channel" CTA.
// Null when the import fell back to the synthetic audio-imports row.
interface ImportParent {
  id: string
  title: string
  slug: string
}

export interface ImportPayload {
  episode_id: string
  canonical_id: string
  title: string
  kind: ImportKind
  source_handle: string
  // Spec #88: what happened, in the user's terms. ``new_episode`` started a
  // fresh import; ``added_existing`` delivered an episode the corpus already
  // had; ``already_in_inbox`` found the user's existing row, untouched.
  outcome: ImportOutcome
  inbox_created: boolean
  inbox_entry: InboxEntry
  parent: ImportParent | null
  // The episode's own parent (including the synthetic audio-imports row),
  // for building a link; ``parent`` is only set for a followable show.
  episode_slug: string
  podcast_slug: string
  episode_state: Episode['state']
  episode_failed: boolean
}

type ImportOutcome = 'new_episode' | 'added_existing' | 'already_in_inbox'

export interface ImportResponse {
  status: string
  timestamp: string
  import: ImportPayload
}

// Remote MCP connector (spec #78 Phase 2). Per-user capability tokens:
// GET returns the caller's token *state* (never the plaintext); POST
// returns the full connector URL exactly once.
export type McpTokenScope = 'read' | 'follows' | 'pipeline'
type McpTokenState = 'none' | 'active' | 'expiring' | 'expired' | 'revoked'

export interface McpTokenInfo {
  enabled: boolean
  state: McpTokenState
  prefix?: string
  scopes?: McpTokenScope[]
  created_at?: string
  expires_at?: string | null
  last_used_at?: string | null
  last_used_ip?: string | null
  revoked_at?: string | null
  // Spec #109 — standard OAuth on /mcp: the one address every reader pastes.
  oauth_enabled?: boolean
  address?: string | null
}

export interface McpTokenInfoResponse extends McpTokenInfo {
  status: string
  timestamp: string
}

export interface McpTokenMintResponse {
  status: string
  timestamp: string
  url: string
  scopes: McpTokenScope[]
  expires_at: string | null
}

// Spec #109 — an MCP client's request waiting on the consent screen.
export interface OAuthPendingResponse {
  status: string
  timestamp: string
  client_name: string | null
  redirect_host: string
  loopback_only: boolean
  requested_scopes: McpTokenScope[]
  offline_access: boolean
}

// Approve or deny: where to send the browser next (the client's callback).
export interface OAuthDecisionResponse {
  status: string
  timestamp: string
  redirect: string
}

// Spec #109 — a connected app (an active OAuth grant).
export interface OAuthGrant {
  id: string
  client_name: string | null
  redirect_host: string
  scopes: McpTokenScope[]
  created_at: string
  last_used_at: string | null
}

export interface OAuthGrantsResponse {
  status: string
  timestamp: string
  grants: OAuthGrant[]
}

// ---------------------------------------------------------------------------
// Spec #104 Phase 4 — the admin console (/api/admin).
// ---------------------------------------------------------------------------

export type AccountStatus = 'active' | 'suspended' | 'banned'
export type AdminUserSort = 'attention' | 'created' | 'last-login' | 'follows' | 'email'

export interface AdminUser {
  id: string
  email: string
  name: string | null
  picture: string | null
  created_at: string
  last_login_at: string | null
  signup_source: string | null
  is_admin: boolean
  status: AccountStatus
  status_reason: string | null
  status_changed_at: string | null
  status_changed_by: string | null
}

export interface AdminUserRow extends AdminUser {
  follows: number
  suspended_follows: number
  feeds_brought_in_24h: number
  feeds_brought_in_total: number
  follows_24h: number
  imports_24h: number
  translations_24h: number
  quota_hits_24h: number
}

export interface AdminUsersResponse {
  users: AdminUserRow[]
  total: number
  offset: number
  limit: number
  has_more: boolean
}

export interface AdminFollow {
  podcast_id: string
  title: string
  slug: string
  image_url: string | null
  introduced: boolean
  suspended: boolean
  other_followers: number
}

export interface AdminAuditEntry {
  id: number
  created_at: string
  actor: 'web' | 'cli' | 'system'
  actor_user_id: string | null
  actor_email?: string | null
  action: string
  target_user_id: string | null
  target_email?: string | null
  details: Record<string, unknown>
}

export interface AdminUserDetail {
  user: AdminUser
  usage_24h: Record<string, number>
  usage_7d: Record<string, number>
  daily_7d: Record<string, number[]>
  follows: AdminFollow[]
  quota_limits: Record<string, number>
  quota_overrides: Record<string, number>
  history: AdminAuditEntry[]
}

export interface AdminAuditResponse {
  entries: AdminAuditEntry[]
  /** Every action the log records (the filter's options). */
  actions: string[]
  total: number
  offset: number
  limit: number
  has_more: boolean
}

export interface AdminSetting {
  key: string
  value: unknown
  source: 'runtime' | 'env'
  default: unknown
  is_default: boolean
  description: string
  updated_at: string | null
  updated_by: string | null
}

export interface AdminSettingsResponse {
  settings: AdminSetting[]
  non_default: Record<string, unknown>
  alert_channels: string[]
}

// ---------------------------------------------------------------------------
// Spec #110 — transcript editor (admin-only; ``transcript.edit``)
// ---------------------------------------------------------------------------
//
// Mirror the op models in thestill/models/transcript_edits.py and the
// routes in thestill/web/routes/api_transcript_edits.py. The transcript the
// editor renders comes from the ordinary transcript endpoint (it serves the
// effective transcript); these carry the op log and the speaker panel.

export type TranscriptEditOpName =
  | 'speaker.rename_label'
  | 'speaker.merge_labels'
  | 'segment.set_speaker'
  | 'segment.set_text'
  | 'segment.set_kind'
  | 'segment.split'
  | 'segment.merge'
  | 'revert'

/** Where a segment op applies: the segment's durable anchors plus the text the editor showed. */
export interface SegmentAnchorInput {
  source_segment_ids: number[]
  source_word_span: WordSpan | null
  start_s: number
  end_s: number
  text: string
}

export interface TranscriptEditOpInput {
  op: TranscriptEditOpName
  anchor: Record<string, unknown>
  args: Record<string, unknown>
}

export type TranscriptEditStatus = 'applied' | 'conflict' | 'reverted' | 'revert'

export interface TranscriptEditConflict {
  edit_id: string
  seq: number
  op: TranscriptEditOpName
  reason: string
  detail: Record<string, unknown>
}

export interface TranscriptEdit {
  id: string
  seq: number
  op: TranscriptEditOpName
  anchor: Record<string, unknown>
  args: Record<string, unknown>
  before: Record<string, unknown>
  reverts: string | null
  session_id: string
  report_id: string | null
  actor_user_id: string | null
  actor_kind: string
  created_at: string
  status: TranscriptEditStatus
  conflict: TranscriptEditConflict | null
}

/** One diarization label as the speaker panel lists it. */
export interface TranscriptSpeaker {
  label: string
  name: string | null
  entity_id: string | null
  segment_ids: number[]
}

export interface TranscriptEditorState {
  episode_id: string
  last_seq: number
  raw_sha256: string | null
  overlay_failed: boolean
  busy: boolean
  edits: TranscriptEdit[]
  conflicts: TranscriptEditConflict[]
  speakers: TranscriptSpeaker[]
  summary_stale_edits: number
  algorithm_version: string
  // Spec #110 §5.6 — our downloaded audio copy is on disk; the editor
  // plays it through /transcript/edits/audio.
  local_audio: boolean
}

export interface TranscriptEditsApplyResponse {
  applied: TranscriptEdit[]
  last_seq: number
}

export interface TranscriptEditsFinishResponse {
  session_ops: number
  refresh: 'queued' | 'deferred' | 'nothing'
  task_id: string | null
}

export interface TranscriptPerson {
  id: string
  canonical_name: string
  matched_alias: string | null
}
