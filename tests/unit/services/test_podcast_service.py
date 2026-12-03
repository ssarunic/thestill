"""
Unit tests for PodcastService.

Tests the service layer business logic with mock repositories and path managers.
"""

import tempfile
from datetime import datetime
from pathlib import Path
from unittest.mock import MagicMock, Mock

import pytest

from thestill.models.podcast import Episode, Podcast
from thestill.repositories.podcast_repository import EpisodeRepository, PodcastRepository
from thestill.services.podcast_service import (
    EpisodeWithIndex,
    PodcastService,
    PodcastWithIndex,
    resolve_summary_preview,
)
from thestill.utils.path_manager import PathManager


@pytest.fixture
def temp_storage():
    """Create temporary storage directory."""
    with tempfile.TemporaryDirectory() as tmpdir:
        yield Path(tmpdir)


@pytest.fixture
def mock_repository():
    """Create mock podcast repository (both interfaces, as every backend implements)."""

    class _PodcastAndEpisodeRepository(PodcastRepository, EpisodeRepository):
        pass

    return Mock(spec=_PodcastAndEpisodeRepository)


@pytest.fixture
def mock_path_manager(temp_storage):
    """Create real PathManager for testing."""
    return PathManager(str(temp_storage))


@pytest.fixture
def sample_podcasts():
    """Create sample podcasts for testing."""
    return [
        Podcast(
            title="Tech Talk",
            description="A tech podcast",
            rss_url="https://example.com/tech.xml",
            episodes=[
                Episode(
                    title="Episode 1",
                    audio_url="https://example.com/ep1.mp3",
                    external_id="ep1",
                    pub_date=datetime(2025, 1, 10),
                    description="First episode",
                    raw_transcript_path="ep1_raw.json",
                    clean_transcript_path="ep1_clean.md",
                ),
                Episode(
                    title="Episode 2",
                    audio_url="https://example.com/ep2.mp3",
                    external_id="ep2",
                    pub_date=datetime(2025, 1, 5),
                    description="Second episode",
                ),
            ],
        ),
        Podcast(
            title="News Daily",
            description="Daily news",
            rss_url="https://example.com/news.xml",
            episodes=[
                Episode(
                    title="News Today",
                    audio_url="https://example.com/news1.mp3",
                    external_id="news1",
                    pub_date=datetime(2025, 1, 15),
                    description="Today's news",
                ),
            ],
        ),
    ]


@pytest.fixture
def mock_feed_manager():
    """Create mock feed manager."""
    mock_fm = MagicMock()
    mock_fm.add_podcast = MagicMock(return_value=True)
    mock_fm.remove_podcast = MagicMock(return_value=True)
    mock_fm.list_podcasts = MagicMock(return_value=[])
    return mock_fm


@pytest.fixture
def file_storage(temp_storage):
    """Spec #35 — real LocalFileStorage rooted at the same tmp_path the
    PathManager uses, so reads/writes round-trip naturally."""
    from thestill.utils.file_storage import LocalFileStorage

    return LocalFileStorage(base_path=str(temp_storage))


@pytest.fixture
def podcast_service(temp_storage, mock_repository, mock_path_manager, mock_feed_manager, file_storage):
    """Create PodcastService with mocked dependencies."""
    service = PodcastService(temp_storage, mock_repository, mock_path_manager, file_storage=file_storage)
    # Replace feed_manager with mock
    service.feed_manager = mock_feed_manager
    return service


class TestPodcastServiceInitialization:
    """Test PodcastService initialization."""

    def test_init_with_string_path(self, mock_repository, mock_path_manager, file_storage):
        """Should accept string path."""
        service = PodcastService("/tmp/test", mock_repository, mock_path_manager, file_storage=file_storage)
        assert service.storage_path == Path("/tmp/test")
        assert service.repository is mock_repository
        assert service.path_manager is mock_path_manager

    def test_init_with_path_object(self, mock_repository, mock_path_manager, file_storage):
        """Should accept Path object."""
        path_obj = Path("/tmp/test")
        service = PodcastService(path_obj, mock_repository, mock_path_manager, file_storage=file_storage)
        assert service.storage_path == path_obj
        assert service.repository is mock_repository
        assert service.path_manager is mock_path_manager


def _wire_repo_lookups(podcast_service, sample_podcasts):
    """Point the mock repository's indexed lookups at the fixtures.

    Spec #69 Phase 4 routed ``get_podcast`` string identifiers to
    ``repository.get`` / ``get_by_slug`` / ``get_by_url`` instead of
    linear-scanning ``feed_manager.list_podcasts()``.
    """
    repo = podcast_service.repository
    repo.get.side_effect = lambda pid: next((p for p in sample_podcasts if p.id == pid), None)
    repo.get_by_slug.side_effect = lambda slug: next((p for p in sample_podcasts if p.slug == slug), None)
    repo.get_by_url.side_effect = lambda url: next((p for p in sample_podcasts if str(p.rss_url) == url), None)


def _wire_list_queries(podcast_service, podcasts):
    """Fake the two SQL-backed list queries over the fixtures.

    ``list_podcast_rows`` (metadata + episode counts, in list order) and
    ``get_all_episodes`` (one podcast's page, ``pub_date DESC NULLS LAST``)
    replaced whole-corpus hydration in ``get_podcasts`` / ``get_episodes``.
    """
    from thestill.models.podcast import EpisodeState

    def rows(podcast_ids=None, q=None, limit=None, offset=0):
        chosen = [p for p in podcasts if podcast_ids is None or p.id in podcast_ids]
        out = [
            {
                "id": p.id,
                "title": p.title,
                "description": p.description,
                "rss_url": str(p.rss_url),
                "slug": p.slug,
                "episodes_count": len(p.episodes),
                "episodes_processed": sum(
                    1 for e in p.episodes if e.state in (EpisodeState.CLEANED, EpisodeState.SUMMARIZED)
                ),
            }
            for p in chosen
        ]
        return out, len(out)

    def page(limit=20, offset=0, podcast_id=None, date_from=None, **_):
        podcast = next(p for p in podcasts if p.id == podcast_id)
        eps = [e for e in podcast.episodes if date_from is None or (e.pub_date and e.pub_date >= date_from)]
        eps.sort(key=lambda e: (e.pub_date is None, -(e.pub_date.timestamp() if e.pub_date else 0)))
        return [(podcast, e) for e in eps[offset : offset + limit]], len(eps)

    podcast_service.repository.list_podcast_rows.side_effect = rows
    podcast_service.repository.get_all_episodes.side_effect = page


class TestAddPodcast:
    """Test add_podcast method."""

    def test_add_podcast_success(self, podcast_service, sample_podcasts):
        """Should add podcast and return it."""
        # Setup mocks - add_podcast now returns the Podcast object directly
        new_podcast = sample_podcasts[0]
        podcast_service.feed_manager.add_podcast.return_value = new_podcast

        # Execute
        result = podcast_service.add_podcast("https://example.com/tech.xml")

        # Verify
        assert result is not None
        assert result.title == new_podcast.title
        podcast_service.feed_manager.add_podcast.assert_called_once_with("https://example.com/tech.xml", precheck=None)

    def test_add_podcast_failure(self, podcast_service, mock_repository):
        """Should return None on failure."""
        # Setup mocks - add_podcast returns None on failure
        podcast_service.feed_manager.add_podcast.return_value = None
        # Also mock the repository fallback to return None
        mock_repository.get_by_url.return_value = None

        # Execute
        result = podcast_service.add_podcast("https://example.com/bad.xml")

        # Verify
        assert result is None


class TestRemovePodcast:
    """Test remove_podcast method."""

    def test_remove_podcast_by_index(self, podcast_service, sample_podcasts):
        """Should remove podcast by index."""
        # Setup mocks
        podcast_service.feed_manager.list_podcasts.return_value = sample_podcasts
        podcast_service.feed_manager.remove_podcast.return_value = True

        # Execute
        result = podcast_service.remove_podcast(1)

        # Verify
        assert result is True
        podcast_service.feed_manager.remove_podcast.assert_called_once_with("https://example.com/tech.xml")

    def test_remove_podcast_by_url(self, podcast_service, sample_podcasts):
        """Should remove podcast by URL."""
        # Setup mocks
        podcast_service.feed_manager.list_podcasts.return_value = sample_podcasts
        podcast_service.feed_manager.remove_podcast.return_value = True
        _wire_repo_lookups(podcast_service, sample_podcasts)

        # Execute
        result = podcast_service.remove_podcast("https://example.com/news.xml")

        # Verify
        assert result is True
        podcast_service.feed_manager.remove_podcast.assert_called_once_with("https://example.com/news.xml")

    def test_remove_podcast_not_found(self, podcast_service, sample_podcasts):
        """Should return False if podcast not found."""
        # Setup mocks
        podcast_service.feed_manager.list_podcasts.return_value = sample_podcasts

        # Execute
        result = podcast_service.remove_podcast(999)

        # Verify
        assert result is False
        podcast_service.feed_manager.remove_podcast.assert_not_called()


class TestGetPodcasts:
    """Test get_podcasts method."""

    def test_get_podcasts_empty(self, podcast_service):
        """Should return empty list when no podcasts."""
        _wire_list_queries(podcast_service, [])

        result = podcast_service.get_podcasts()

        # Verify
        assert result == []

    def test_get_podcasts_with_data(self, podcast_service, sample_podcasts):
        """Should return podcasts with index numbers."""
        _wire_list_queries(podcast_service, sample_podcasts)

        result = podcast_service.get_podcasts()

        # Verify
        assert len(result) == 2
        assert isinstance(result[0], PodcastWithIndex)
        assert result[0].index == 1
        assert result[0].title == "Tech Talk"
        assert result[0].episodes_count == 2
        assert result[0].episodes_processed == 1

        assert result[1].index == 2
        assert result[1].title == "News Daily"
        assert result[1].episodes_count == 1
        assert result[1].episodes_processed == 0

    def test_get_podcasts_filtered_by_ids(self, podcast_service, sample_podcasts):
        """``podcast_ids`` narrows in the query; indices follow the narrowed list."""
        _wire_list_queries(podcast_service, sample_podcasts)

        result = podcast_service.get_podcasts(podcast_ids=[sample_podcasts[1].id])

        assert [(p.index, p.title) for p in result] == [(1, "News Daily")]
        podcast_service.feed_manager.list_podcasts.assert_not_called()


class TestGetPodcast:
    """Test get_podcast method."""

    def test_get_podcast_by_valid_index(self, podcast_service, sample_podcasts):
        """Should get podcast by 1-based index."""
        # Setup mocks
        podcast_service.feed_manager.list_podcasts.return_value = sample_podcasts

        # Execute
        result = podcast_service.get_podcast(1)

        # Verify
        assert result is not None
        assert result.title == "Tech Talk"

    def test_get_podcast_by_invalid_index(self, podcast_service, sample_podcasts):
        """Should return None for invalid index."""
        # Setup mocks
        podcast_service.feed_manager.list_podcasts.return_value = sample_podcasts

        # Execute
        result = podcast_service.get_podcast(999)

        # Verify
        assert result is None

    def test_get_podcast_by_url(self, podcast_service, sample_podcasts):
        """Should get podcast by RSS URL."""
        # Setup mocks
        podcast_service.feed_manager.list_podcasts.return_value = sample_podcasts
        _wire_repo_lookups(podcast_service, sample_podcasts)

        # Execute
        result = podcast_service.get_podcast("https://example.com/news.xml")

        # Verify
        assert result is not None
        assert result.title == "News Daily"

    def test_get_podcast_by_string_number(self, podcast_service, sample_podcasts):
        """Should convert string number to int."""
        # Setup mocks
        podcast_service.feed_manager.list_podcasts.return_value = sample_podcasts

        # Execute
        result = podcast_service.get_podcast("2")

        # Verify
        assert result is not None
        assert result.title == "News Daily"

    def test_get_podcast_not_found(self, podcast_service, sample_podcasts):
        """Should return None if URL not found."""
        # Setup mocks
        podcast_service.feed_manager.list_podcasts.return_value = sample_podcasts
        _wire_repo_lookups(podcast_service, sample_podcasts)

        # Execute
        result = podcast_service.get_podcast("https://example.com/notfound.xml")

        # Verify
        assert result is None


class TestGetEpisode:
    """Test get_episode method."""

    def test_get_episode_by_index(self, podcast_service, sample_podcasts):
        """Should get episode by 1-based index (1=latest)."""
        # Setup mocks
        podcast_service.feed_manager.list_podcasts.return_value = sample_podcasts

        # Execute - Episode 1 has pub_date 2025-01-10, Episode 2 has 2025-01-05
        # Sorted by date desc, so index 1 = Episode 1 (latest)
        result = podcast_service.get_episode(1, 1)

        # Verify
        assert result is not None
        assert result.title == "Episode 1"  # Latest by date

    def test_get_episode_latest_keyword(self, podcast_service, sample_podcasts):
        """Should get latest episode with 'latest' keyword."""
        # Setup mocks
        podcast_service.feed_manager.list_podcasts.return_value = sample_podcasts

        # Execute
        result = podcast_service.get_episode(1, "latest")

        # Verify
        assert result is not None
        assert result.title == "Episode 1"

    def test_get_episode_by_date(self, podcast_service, sample_podcasts):
        """Should get episode by date string."""
        # Setup mocks
        podcast_service.feed_manager.list_podcasts.return_value = sample_podcasts

        # Execute
        result = podcast_service.get_episode(1, "2025-01-05")

        # Verify
        assert result is not None
        assert result.title == "Episode 2"

    def test_get_episode_by_guid(self, podcast_service, sample_podcasts):
        """Should get episode by GUID."""
        # Setup mocks
        podcast_service.feed_manager.list_podcasts.return_value = sample_podcasts

        # Execute
        result = podcast_service.get_episode(1, "ep2")

        # Verify
        assert result is not None
        assert result.title == "Episode 2"

    def test_get_episode_string_number(self, podcast_service, sample_podcasts):
        """Should convert string number to int."""
        # Setup mocks
        podcast_service.feed_manager.list_podcasts.return_value = sample_podcasts

        # Execute
        result = podcast_service.get_episode(1, "2")

        # Verify
        assert result is not None
        assert result.title == "Episode 2"

    def test_get_episode_podcast_not_found(self, podcast_service, sample_podcasts):
        """Should return None if podcast not found."""
        # Setup mocks
        podcast_service.feed_manager.list_podcasts.return_value = sample_podcasts

        # Execute
        result = podcast_service.get_episode(999, 1)

        # Verify
        assert result is None

    def test_get_episode_no_episodes(self, podcast_service):
        """Should return None if podcast has no episodes."""
        # Setup mocks
        empty_podcast = Podcast(
            title="Empty",
            description="No episodes",
            rss_url="https://example.com/empty.xml",
            episodes=[],
        )
        podcast_service.feed_manager.list_podcasts.return_value = [empty_podcast]

        # Execute
        result = podcast_service.get_episode(1, 1)

        # Verify
        assert result is None


class TestGetEpisodes:
    """Test get_episodes method."""

    def test_get_episodes_basic(self, podcast_service, sample_podcasts, mock_path_manager, temp_storage):
        """Should list episodes with indices."""
        # Setup mocks
        podcast_service.feed_manager.list_podcasts.return_value = sample_podcasts
        _wire_list_queries(podcast_service, sample_podcasts)
        podcast_service.repository.set_episode_summary_preview = Mock()
        # Spec #35 — paths must be UNDER the storage root for to_relative()
        # to work, but the files themselves don't need to exist; the new
        # FileStorage-backed reads handle FileNotFoundError gracefully.
        missing_under_root = temp_storage / "nonexistent.dat"
        mock_path_manager.raw_transcript_file = Mock(return_value=missing_under_root)
        mock_path_manager.clean_transcript_file = Mock(return_value=missing_under_root)
        mock_path_manager.summary_file = Mock(return_value=missing_under_root)

        # Execute
        result = podcast_service.get_episodes(1)

        # Verify
        assert len(result) == 2
        assert isinstance(result[0], EpisodeWithIndex)
        assert result[0].podcast_index == 1
        assert result[0].episode_index == 1  # Latest by date
        assert result[0].title == "Episode 1"
        assert result[0].state == "cleaned"
        assert result[0].transcript_available is True  # from the path column, no file probe
        assert result[1].transcript_available is False

    def test_get_episodes_pages_in_the_query(self, podcast_service, sample_podcasts):
        """Offset/limit reach the repository; episode_index continues across pages."""
        podcast_service.feed_manager.list_podcasts.return_value = sample_podcasts
        _wire_list_queries(podcast_service, sample_podcasts)

        result = podcast_service.get_episodes(1, limit=1, offset=1)

        assert [(e.episode_index, e.title) for e in result] == [(2, "Episode 2")]
        kwargs = podcast_service.repository.get_all_episodes.call_args.kwargs
        assert (kwargs["limit"], kwargs["offset"], kwargs["podcast_id"]) == (1, 1, sample_podcasts[0].id)
        assert podcast_service.get_episodes_count(1) == 2

    def test_get_episodes_podcast_not_found(self, podcast_service, sample_podcasts):
        """Should return None if podcast not found."""
        # Setup mocks
        podcast_service.feed_manager.list_podcasts.return_value = sample_podcasts

        # Execute
        result = podcast_service.get_episodes(999)

        # Verify
        assert result is None


class TestGetTranscript:
    """Test get_transcript method."""

    def test_get_transcript_success(self, podcast_service, sample_podcasts, temp_storage):
        """Should return transcript content."""
        # Setup mocks
        podcast_service.feed_manager.list_podcasts.return_value = sample_podcasts

        # Create actual transcript file
        transcript_path = temp_storage / "clean_transcripts" / "ep1_clean.md"
        transcript_path.parent.mkdir(parents=True, exist_ok=True)
        transcript_path.write_text("# Episode 1 Transcript\nThis is the content.")

        # Execute
        result = podcast_service.get_transcript(1, 1)

        # Verify - result is now a TranscriptResult object
        assert result is not None
        assert "Episode 1 Transcript" in result.content
        assert "This is the content" in result.content
        assert result.transcript_type == "cleaned"

    def test_get_transcript_episode_not_found(self, podcast_service, sample_podcasts):
        """Should return None if episode not found."""
        # Setup mocks
        podcast_service.feed_manager.list_podcasts.return_value = sample_podcasts

        # Execute
        result = podcast_service.get_transcript(1, "nonexistent")

        # Verify
        assert result is None

    def test_get_transcript_not_processed(self, podcast_service, sample_podcasts):
        """Should return N/A message if not processed."""
        # Setup mocks
        podcast_service.feed_manager.list_podcasts.return_value = sample_podcasts

        # Execute - Episode 2 is not processed
        result = podcast_service.get_transcript(1, 2)

        # Verify - result is now a TranscriptResult object
        assert result is not None
        assert "N/A" in result.content
        assert result.transcript_type is None

    def test_get_transcript_file_not_found(self, podcast_service, sample_podcasts):
        """Should return N/A message if file not found."""
        # Setup mocks
        podcast_service.feed_manager.list_podcasts.return_value = sample_podcasts

        # Execute - Episode 1 is processed but file doesn't exist
        result = podcast_service.get_transcript(1, 1)

        # Verify - result is now a TranscriptResult object
        assert result is not None
        assert "N/A" in result.content
        assert result.transcript_type is None


class TestEdgeCases:
    """Test edge cases and error handling."""

    def test_zero_index(self, podcast_service, sample_podcasts):
        """Should handle zero index gracefully."""
        podcast_service.feed_manager.list_podcasts.return_value = sample_podcasts
        result = podcast_service.get_podcast(0)
        assert result is None

    def test_negative_index(self, podcast_service, sample_podcasts):
        """Should handle negative index gracefully."""
        podcast_service.feed_manager.list_podcasts.return_value = sample_podcasts
        result = podcast_service.get_podcast(-1)
        assert result is None

    def test_empty_url(self, podcast_service):
        """Should handle empty URL gracefully."""
        podcast_service.feed_manager.list_podcasts.return_value = []
        _wire_repo_lookups(podcast_service, [])
        result = podcast_service.get_podcast("")
        assert result is None


# ============================================================================
# resolve_summary_preview — shared lazy backfill (spec #69 Phase 6.5)
# ============================================================================


def _preview_episode(**overrides):
    fields = dict(
        id="ep-1",
        external_id="guid-1",
        title="Ep",
        description="",
        audio_url="https://example.com/a.mp3",
    )
    fields.update(overrides)
    return Episode(**fields)


def _preview_deps():
    repository = MagicMock()
    path_manager = MagicMock()
    path_manager.summary_file.side_effect = lambda name: f"/data/summaries/{name}"
    path_manager.to_relative.side_effect = lambda path: str(path).removeprefix("/data/")
    file_storage = MagicMock()
    return repository, path_manager, file_storage


def test_resolve_summary_preview_returns_stored_value_without_reading():
    repository, path_manager, file_storage = _preview_deps()
    episode = _preview_episode(summary_path="ep.md", summary_preview="Stored gist.")

    assert (
        resolve_summary_preview(episode, repository=repository, path_manager=path_manager, file_storage=file_storage)
        == "Stored gist."
    )
    file_storage.read_text.assert_not_called()
    repository.set_episode_summary_preview.assert_not_called()


def test_resolve_summary_preview_treats_persisted_empty_string_as_none_without_reading():
    repository, path_manager, file_storage = _preview_deps()
    episode = _preview_episode(summary_path="ep.md", summary_preview="")

    assert (
        resolve_summary_preview(episode, repository=repository, path_manager=path_manager, file_storage=file_storage)
        is None
    )
    file_storage.read_text.assert_not_called()


def test_resolve_summary_preview_backfills_from_file_once():
    repository, path_manager, file_storage = _preview_deps()
    file_storage.read_text.return_value = "## 1. 🎙️ The Gist\nHost intro.\nA sharp two-line gist.\n\n## 2. Next\n"
    episode = _preview_episode(summary_path="ep.md", summary_preview=None)

    preview = resolve_summary_preview(
        episode, repository=repository, path_manager=path_manager, file_storage=file_storage
    )

    assert preview == "A sharp two-line gist."
    file_storage.read_text.assert_called_once_with("summaries/ep.md")
    repository.set_episode_summary_preview.assert_called_once_with("ep-1", "A sharp two-line gist.")


def test_resolve_summary_preview_persists_empty_marker_when_nothing_extractable():
    repository, path_manager, file_storage = _preview_deps()
    file_storage.read_text.return_value = "No gist section here."
    episode = _preview_episode(summary_path="ep.md", summary_preview=None)

    assert (
        resolve_summary_preview(episode, repository=repository, path_manager=path_manager, file_storage=file_storage)
        is None
    )
    repository.set_episode_summary_preview.assert_called_once_with("ep-1", "")


def test_resolve_summary_preview_missing_file_is_none_and_not_persisted():
    repository, path_manager, file_storage = _preview_deps()
    file_storage.read_text.side_effect = FileNotFoundError
    episode = _preview_episode(summary_path="ep.md", summary_preview=None)

    assert (
        resolve_summary_preview(episode, repository=repository, path_manager=path_manager, file_storage=file_storage)
        is None
    )
    repository.set_episode_summary_preview.assert_not_called()


def test_resolve_summary_preview_without_summary_is_none():
    repository, path_manager, file_storage = _preview_deps()
    episode = _preview_episode(summary_path=None, summary_preview=None)

    assert (
        resolve_summary_preview(episode, repository=repository, path_manager=path_manager, file_storage=file_storage)
        is None
    )
    file_storage.read_text.assert_not_called()
