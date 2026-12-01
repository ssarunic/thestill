# Transcription Providers

This guide covers setup and configuration for all supported transcription providers.

## Provider Comparison

| Feature | Whisper (Local) | Parakeet (Local) | Google Cloud | ElevenLabs | Dalston (Self-hosted) |
|---------|----------------|------------------|--------------|------------|----------------------|
| **Cost** | Free (local CPU/GPU) | Free (local CPU/GPU) | ~$0.024-0.048/min | Per audio hour | Free (your hardware) |
| **Privacy** | Fully local | Fully local | Audio sent to Google | Audio sent to ElevenLabs | Stays on your infrastructure |
| **Speed** | Depends on hardware | Fast on GPU | Fast (cloud) | Fast (cloud) | Depends on server hardware |
| **Diarization** | Requires HuggingFace + pyannote | Not supported | Built-in | Built-in | Built-in |
| **Accuracy** | Good | Good | Excellent | Excellent | Depends on model |
| **Languages** | Multi-language | English only | Multi-language | Multi-language | Depends on model |
| **Max Speakers** | Depends on model | N/A | Varies | 32 | Depends on model |
| **Max File Size** | Memory limited | Memory limited | Chunked via GCS | 2GB | Server limited |
| **Network** | Not required | Not required | Required | Required | Local network only |

## Whisper (Local Transcription)

### Basic Setup

```bash
# Install dependencies
pip install -e .

# Configure .env
TRANSCRIPTION_PROVIDER=whisper
WHISPER_MODEL=base  # Options: tiny, base, small, medium, large
```

### With Speaker Diarization

1. **Get HuggingFace Token**:
   - Create account at <https://huggingface.co>
   - Get token from <https://huggingface.co/settings/tokens>
   - Accept model license at <https://huggingface.co/pyannote/speaker-diarization-3.1>

2. **Configure .env**:

   ```bash
   ENABLE_DIARIZATION=true
   HUGGINGFACE_TOKEN=your_token_here
   MIN_SPEAKERS=  # Optional: minimum speakers (auto-detect if empty)
   MAX_SPEAKERS=  # Optional: maximum speakers (auto-detect if empty)
   ```

### How it works

WhisperXTranscriber with diarization enabled:

1. Transcribes audio with WhisperX (improved alignment)
2. Aligns output for accurate word-level timestamps
3. Runs pyannote.audio speaker diarization
4. Assigns speaker labels to segments
5. Falls back to standard Whisper if diarization fails

## NVIDIA Parakeet (Local Transcription)

### Setup

```bash
# Install dependencies (torch, transformers, librosa)
pip install -e .
pip install '.[local-transcription]'

# Configure .env
TRANSCRIPTION_PROVIDER=parakeet
WHISPER_DEVICE=auto  # Options: auto, cpu, cuda
```

### How it works

- Uses NVIDIA's Parakeet TDT 1.1B model via HuggingFace Transformers
- English-only (language parameter is ignored)
- No speaker diarization support
- No word-level timestamps
- Processes audio in 30-second chunks for long files

### Limitations

- English only
- No speaker diarization
- No custom prompts (API parameters accepted for compatibility but ignored)
- No word-level timestamps

## Google Cloud Speech-to-Text (Cloud Transcription)

### Setup

1. Create Google Cloud project at <https://console.cloud.google.com/>
2. Enable Speech-to-Text API
3. Create service account and download JSON key:
   - Go to <https://console.cloud.google.com/apis/credentials>
   - Create service account → Download JSON key
4. Configure .env:

   ```bash
   TRANSCRIPTION_PROVIDER=google
   GOOGLE_APP_CREDENTIALS=/path/to/service-account-key.json
   GOOGLE_CLOUD_PROJECT_ID=your-project-id
   GOOGLE_STORAGE_BUCKET=  # Optional: for files >10MB (auto-created if empty)
   ENABLE_DIARIZATION=true  # Built-in diarization (no HuggingFace token needed)
   ```

### How it works

- Always transcribes via Chirp 3's `BatchRecognize` API: audio is uploaded to a
  Google Cloud Storage bucket (auto-created if `GOOGLE_STORAGE_BUCKET` is
  empty) and the transcript is downloaded once the batch job completes —
  there is no separate small-file synchronous path
- Audio longer than 12 minutes is automatically split into chunks (with a
  1-minute overlap for merging) and transcribed in parallel, supporting
  episodes up to 8 hours long
- Language comes from the podcast's configured language (populated from RSS
  metadata when the podcast was added)
- Built-in speaker diarization (no additional setup required)

### Pricing

- Standard recognition: ~$0.024/minute
- With speaker diarization: ~$0.048/minute
- See: <https://cloud.google.com/speech-to-text/pricing>

## ElevenLabs Speech-to-Text (Cloud Transcription)

### Setup

1. Create ElevenLabs account at <https://elevenlabs.io>
2. Get API key from <https://elevenlabs.io/app/settings/api-keys>
3. Configure .env:

   ```bash
   TRANSCRIPTION_PROVIDER=elevenlabs
   ELEVENLABS_API_KEY=your-api-key-here
   ELEVENLABS_MODEL=scribe_v1  # Options: scribe_v1, scribe_v1_experimental
   ELEVENLABS_BASE_URL=  # Optional: override API base URL (for ElevenLabs-compatible servers like Dalston)
   ENABLE_DIARIZATION=true  # Built-in diarization (up to 32 speakers)
   ```

### How it works

- Uses Scribe v1 model for high-accuracy transcription
- Supports files up to 2GB
- Built-in speaker diarization (up to 32 speakers)
- Word-level timestamps
- Language auto-detection (or specify with language code)
- Optional audio event detection (laughter, applause, etc.)

### Async / Webhook Mode

For long episodes, the CLI submits ElevenLabs jobs asynchronously instead of blocking on a synchronous request. Optional settings:

```bash
ELEVENLABS_ASYNC_THRESHOLD_MB=0     # Use async mode for files larger than N MB (0 = always async when async mode is active)
ELEVENLABS_WEBHOOK_SECRET=          # HMAC secret for verifying webhook callback signatures
ELEVENLABS_WEBHOOK_REQUIRE_METADATA=true  # Require episode_id metadata in webhook callbacks (default: true)
```

Async mode is enabled by the caller: the CLI uses async (polling or webhook), while the web worker transcribes synchronously.

### Pricing

- See: <https://elevenlabs.io/pricing>
- Billed per audio hour

## Dalston (Self-Hosted Transcription Server)

### Setup

1. Run a Dalston transcription server on your own hardware
2. Configure .env:

   ```bash
   TRANSCRIPTION_PROVIDER=dalston
   DALSTON_BASE_URL=http://localhost:8000  # Dalston server URL
   DALSTON_API_KEY=  # Optional: API key for Dalston authentication
   DALSTON_MODEL=    # Optional: transcription model/engine (e.g., whisper-large-v3)
   ENABLE_DIARIZATION=true  # Built-in diarization
   ```

### How it works

- Sends audio to your self-hosted Dalston server for transcription
- Supports speaker diarization
- `DALSTON_BASE_URL`, `DALSTON_API_KEY`, and `DALSTON_MODEL` are all optional;
  `DALSTON_BASE_URL` defaults to `http://localhost:8000` when unset
- Audio never leaves your infrastructure

## Common Configuration

### Transcript Output Format (all providers)

```
[00:15] [SPEAKER_01] Welcome to the podcast.
[00:18] [SPEAKER_02] Thanks for having me.
```

### Configuration Options (all providers)

- `ENABLE_DIARIZATION`: Enable/disable speaker identification
- `DIARIZATION_MODEL`: Diarization model for local pyannote-based diarization (default: `pyannote/speaker-diarization-3.1`)
- `MIN_SPEAKERS`: Minimum speakers (leave empty for auto-detect)
- `MAX_SPEAKERS`: Maximum speakers (leave empty for auto-detect)

### Recommendation

Leave `MIN_SPEAKERS` and `MAX_SPEAKERS` empty for most podcasts. Both Google and Whisper/pyannote have sensible internal defaults and auto-detection works well. Only set explicit values if you know the exact speaker count (e.g., solo show, fixed two-host format).
