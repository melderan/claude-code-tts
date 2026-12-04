"""Tests for the Handy audio analyzer."""

import json
import math
import os
import sqlite3
import struct
import time
import wave
from pathlib import Path

import pytest

from claude_code_tts.handy import (
    AnalysisResult,
    AudioFeatures,
    _autocorrelation_pitch,
    _detect_pauses,
    _init_speech_history_db,
    _read_pcm_samples,
    _rms,
    _windowed_rms,
    analyze_all_recordings,
    analyze_wav,
    get_recent_analysis,
    get_recent_tone,
    get_speech_history,
    save_speech_wav,
    store_analysis,
    summarize_tone,
)

# --- Test helpers ---

def make_sine_wav(path: Path, freq_hz: float = 200.0, duration: float = 1.0,
                  sample_rate: int = 16000, amplitude: float = 0.5) -> None:
    """Generate a sine wave WAV file."""
    n_samples = int(sample_rate * duration)
    samples = []
    for i in range(n_samples):
        t = i / sample_rate
        value = int(amplitude * 32767 * math.sin(2 * math.pi * freq_hz * t))
        samples.append(max(-32768, min(32767, value)))

    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sample_rate)
        w.writeframes(struct.pack(f"<{len(samples)}h", *samples))


def make_silent_wav(path: Path, duration: float = 1.0,
                    sample_rate: int = 16000) -> None:
    """Generate a silent WAV file."""
    make_sine_wav(path, freq_hz=0.0, duration=duration, sample_rate=sample_rate,
                  amplitude=0.0)


def make_speech_like_wav(path: Path, duration: float = 5.0,
                         sample_rate: int = 16000) -> None:
    """Generate a WAV that mimics speech: voiced segments with pauses."""
    n_samples = int(sample_rate * duration)
    samples = []
    for i in range(n_samples):
        t = i / sample_rate
        # Voiced for 0.8s, silent for 0.4s, repeating
        cycle_pos = t % 1.2
        if cycle_pos < 0.8:
            # Voiced segment at ~150 Hz
            value = int(0.3 * 32767 * math.sin(2 * math.pi * 150 * t))
        else:
            value = 0
        samples.append(max(-32768, min(32767, value)))

    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sample_rate)
        w.writeframes(struct.pack(f"<{len(samples)}h", *samples))


# --- Unit tests ---

class TestRMS:
    def test_silence(self):
        assert _rms([0.0] * 100) == 0.0

    def test_unit_signal(self):
        assert abs(_rms([1.0] * 100) - 1.0) < 0.001

    def test_known_value(self):
        # RMS of [1, -1, 1, -1] = 1.0
        assert abs(_rms([1.0, -1.0, 1.0, -1.0]) - 1.0) < 0.001

    def test_empty(self):
        assert _rms([]) == 0.0


class TestWindowedRMS:
    def test_returns_list(self):
        samples = [0.5] * 1600  # 100ms at 16kHz
        energies = _windowed_rms(samples, 16000, window_ms=30)
        assert isinstance(energies, list)
        assert len(energies) > 0

    def test_silence_is_zero(self):
        samples = [0.0] * 1600
        energies = _windowed_rms(samples, 16000, window_ms=30)
        assert all(e == 0.0 for e in energies)


class TestPauseDetection:
    def test_no_pauses_in_constant_signal(self):
        energies = [0.1] * 100
        count, total = _detect_pauses(energies)
        assert count == 0

    def test_detects_silence_gap(self):
        # 100 voiced + 50 silent + 100 voiced (at 30ms/2 = 15ms hop)
        # 50 windows * 15ms = 750ms > 300ms threshold
        energies = [0.1] * 100 + [0.001] * 50 + [0.1] * 100
        count, total = _detect_pauses(energies, window_ms=30, min_pause_ms=300)
        assert count >= 1

    def test_short_silence_ignored(self):
        # 5 silent windows * 15ms hop = 75ms < 300ms threshold
        energies = [0.1] * 50 + [0.001] * 5 + [0.1] * 50
        count, _ = _detect_pauses(energies, window_ms=30, min_pause_ms=300)
        assert count == 0


class TestAutocorrelationPitch:
    def test_detects_known_frequency(self):
        """Generate a 200 Hz sine and verify pitch detection."""
        sample_rate = 16000
        freq = 200.0
        duration = 0.05  # 50ms window
        n = int(sample_rate * duration)
        samples = [math.sin(2 * math.pi * freq * i / sample_rate) for i in range(n)]
        detected = _autocorrelation_pitch(samples, sample_rate)
        # Allow 10% tolerance
        assert abs(detected - freq) / freq < 0.10, f"Expected ~{freq}Hz, got {detected}Hz"

    def test_silence_returns_zero(self):
        samples = [0.0] * 800
        assert _autocorrelation_pitch(samples, 16000) == 0.0

    def test_low_pitch(self):
        """Detect a 100 Hz tone (male voice range)."""
        sample_rate = 16000
        freq = 100.0
        n = int(sample_rate * 0.05)
        samples = [math.sin(2 * math.pi * freq * i / sample_rate) for i in range(n)]
        detected = _autocorrelation_pitch(samples, sample_rate)
        assert abs(detected - freq) / freq < 0.15


class TestAnalyzeWav:
    def test_sine_wave(self, tmp_path):
        wav = tmp_path / "test.wav"
        make_sine_wav(wav, freq_hz=200, duration=2.0, amplitude=0.3)
        features = analyze_wav(wav, transcript="hello world test words here now")
        assert features.duration_seconds == pytest.approx(2.0, abs=0.1)
        assert features.rms_energy > 0
        assert features.pitch_mean_hz > 0
        assert features.speaking_rate_wps > 0

    def test_silent_wav(self, tmp_path):
        wav = tmp_path / "silent.wav"
        make_silent_wav(wav, duration=1.0)
        features = analyze_wav(wav)
        assert features.rms_energy == pytest.approx(0.0, abs=0.001)
        assert features.energy_label == "low"

    def test_speech_like(self, tmp_path):
        wav = tmp_path / "speech.wav"
        make_speech_like_wav(wav, duration=5.0)
        features = analyze_wav(wav, transcript="one two three four five six seven eight")
        assert features.pause_count >= 1
        assert features.pause_total_seconds > 0
        assert features.speaking_rate_wps > 0

    def test_labels_assigned(self, tmp_path):
        wav = tmp_path / "test.wav"
        make_sine_wav(wav, duration=1.0, amplitude=0.5)
        features = analyze_wav(wav)
        assert features.energy_label in ("low", "medium", "high")
        assert features.expressiveness_label in ("flat", "moderate", "animated")
        assert features.pace_label in ("slow", "moderate", "fast")


class TestSummarizeTone:
    def test_high_energy_animated(self):
        features = AudioFeatures(
            duration_seconds=5.0, rms_energy=0.15, energy_variance=0.08,
            peak_energy=0.3, pitch_mean_hz=200, pitch_range_hz=150,
            pitch_variance=40, speaking_rate_wps=4.0, pause_count=0,
            pause_total_seconds=0, pause_ratio=0.0,
            energy_label="high", expressiveness_label="animated", pace_label="fast",
        )
        summary = summarize_tone(features)
        assert "high energy" in summary
        assert "animated" in summary
        assert "fast" in summary

    def test_neutral_tone(self):
        features = AudioFeatures(
            duration_seconds=5.0, rms_energy=0.08, energy_variance=0.03,
            peak_energy=0.15, pitch_mean_hz=150, pitch_range_hz=30,
            pitch_variance=10, speaking_rate_wps=2.5, pause_count=1,
            pause_total_seconds=0.5, pause_ratio=0.1,
            energy_label="medium", expressiveness_label="moderate", pace_label="moderate",
        )
        summary = summarize_tone(features)
        assert summary == "neutral tone"

    def test_frequent_pauses(self):
        features = AudioFeatures(
            duration_seconds=10.0, rms_energy=0.05, energy_variance=0.02,
            peak_energy=0.1, pitch_mean_hz=120, pitch_range_hz=20,
            pitch_variance=5, speaking_rate_wps=2.0, pause_count=5,
            pause_total_seconds=4.0, pause_ratio=0.4,
            energy_label="medium", expressiveness_label="moderate", pace_label="moderate",
        )
        summary = summarize_tone(features)
        assert "pauses" in summary


class TestSQLiteStorage:
    def test_store_and_retrieve(self, tmp_path):
        db = tmp_path / "test_analysis.db"
        features = AudioFeatures(
            duration_seconds=5.0, rms_energy=0.08, energy_variance=0.03,
            peak_energy=0.15, pitch_mean_hz=150, pitch_range_hz=50,
            pitch_variance=15, speaking_rate_wps=3.0, pause_count=2,
            pause_total_seconds=1.5, pause_ratio=0.3,
            energy_label="medium", expressiveness_label="moderate", pace_label="moderate",
        )
        result = AnalysisResult(
            file_name="test.wav", timestamp=1000, transcript="hello world",
            features=features, analyzed_at=time.time(),
        )
        store_analysis(result, db_path=db)

        # Retrieve
        recent = get_recent_analysis(max_age_seconds=60.0, db_path=db)
        assert recent is not None
        assert recent.file_name == "test.wav"
        assert recent.transcript == "hello world"
        assert recent.features.pitch_mean_hz == 150

    def test_recent_tone(self, tmp_path):
        db = tmp_path / "test_analysis.db"
        features = AudioFeatures(
            duration_seconds=5.0, rms_energy=0.15, energy_variance=0.08,
            peak_energy=0.3, pitch_mean_hz=200, pitch_range_hz=150,
            pitch_variance=40, speaking_rate_wps=4.0, pause_count=0,
            pause_total_seconds=0, pause_ratio=0.0,
            energy_label="high", expressiveness_label="animated", pace_label="fast",
        )
        result = AnalysisResult(
            file_name="test.wav", timestamp=1000, transcript="hello",
            features=features, analyzed_at=time.time(),
        )
        store_analysis(result, db_path=db)

        tone = get_recent_tone(max_age_seconds=60.0, db_path=db)
        assert tone is not None
        assert "high energy" in tone

    def test_no_recent_when_old(self, tmp_path):
        db = tmp_path / "test_analysis.db"
        features = AudioFeatures(
            duration_seconds=5.0, rms_energy=0.08, energy_variance=0.03,
            peak_energy=0.15, pitch_mean_hz=150, pitch_range_hz=50,
            pitch_variance=15, speaking_rate_wps=3.0, pause_count=2,
            pause_total_seconds=1.5, pause_ratio=0.3,
            energy_label="medium", expressiveness_label="moderate", pace_label="moderate",
        )
        result = AnalysisResult(
            file_name="test.wav", timestamp=1000, transcript="hello",
            features=features, analyzed_at=time.time() - 120,  # 2 minutes ago
        )
        store_analysis(result, db_path=db)

        tone = get_recent_tone(max_age_seconds=30.0, db_path=db)
        assert tone is None

    def test_upsert_on_duplicate(self, tmp_path):
        db = tmp_path / "test_analysis.db"
        features = AudioFeatures(
            duration_seconds=5.0, rms_energy=0.08, energy_variance=0.03,
            peak_energy=0.15, pitch_mean_hz=150, pitch_range_hz=50,
            pitch_variance=15, speaking_rate_wps=3.0, pause_count=2,
            pause_total_seconds=1.5, pause_ratio=0.3,
            energy_label="medium", expressiveness_label="moderate", pace_label="moderate",
        )
        result = AnalysisResult(
            file_name="same.wav", timestamp=1000, transcript="v1",
            features=features, analyzed_at=time.time(),
        )
        store_analysis(result, db_path=db)
        result.transcript = "v2"
        store_analysis(result, db_path=db)

        conn = sqlite3.connect(str(db))
        count = conn.execute("SELECT COUNT(*) FROM voice_analysis").fetchone()[0]
        conn.close()
        assert count == 1  # Upserted, not duplicated


class TestAnalyzeAllRecordings:
    def test_skips_already_analyzed(self, tmp_path):
        recordings_dir = tmp_path / "recordings"
        recordings_dir.mkdir()
        db = tmp_path / "analysis.db"

        # Create two WAV files
        make_sine_wav(recordings_dir / "a.wav", duration=0.5)
        make_sine_wav(recordings_dir / "b.wav", duration=0.5)

        # Analyze once
        results1 = analyze_all_recordings(recordings_dir, db)
        assert len(results1) == 2

        # Analyze again -- should skip both
        results2 = analyze_all_recordings(recordings_dir, db)
        assert len(results2) == 0

    def test_picks_up_new_files(self, tmp_path):
        recordings_dir = tmp_path / "recordings"
        recordings_dir.mkdir()
        db = tmp_path / "analysis.db"

        make_sine_wav(recordings_dir / "a.wav", duration=0.5)
        analyze_all_recordings(recordings_dir, db)

        # Add a new file
        make_sine_wav(recordings_dir / "b.wav", duration=0.5)
        results = analyze_all_recordings(recordings_dir, db)
        assert len(results) == 1
        assert results[0].file_name == "b.wav"


class TestSpeechHistory:
    def test_save_and_retrieve(self, tmp_path):
        hist_dir = tmp_path / "history"
        db = tmp_path / "analysis.db"
        wav = tmp_path / "test.wav"
        make_sine_wav(wav, duration=0.5)

        result = save_speech_wav(
            wav, session_id="test-session", project="test-project",
            persona="claude-prime", text="Hello world", speed=2.0,
            history_dir=hist_dir, db_path=db,
        )
        assert result is not None
        assert result.exists()
        assert hist_dir.exists()

        history = get_speech_history(limit=10, db_path=db)
        assert len(history) == 1
        assert history[0]["text"] == "Hello world"
        assert history[0]["persona"] == "claude-prime"
        assert history[0]["duration_seconds"] > 0

    def test_enforces_limit(self, tmp_path):
        hist_dir = tmp_path / "history"
        db = tmp_path / "analysis.db"

        for i in range(5):
            wav = tmp_path / f"test_{i}.wav"
            make_sine_wav(wav, duration=0.2)
            save_speech_wav(
                wav, text=f"msg {i}", history_limit=3,
                history_dir=hist_dir, db_path=db,
            )

        # Only 3 should remain
        history = get_speech_history(limit=10, db_path=db)
        assert len(history) == 3
        # Most recent should be last one saved
        assert history[0]["text"] == "msg 4"

        # Only 3 WAV files on disk
        wav_files = list(hist_dir.glob("*.wav"))
        assert len(wav_files) == 3

    def test_saves_in_one_millisecond_keep_their_own_files(self, tmp_path, monkeypatch):
        """Saves that share a timestamp get distinct files; the trim deletes only its own."""
        hist_dir = tmp_path / "history"
        db = tmp_path / "analysis.db"
        monkeypatch.setattr("claude_code_tts.handy.time.time", lambda: 1792973193.452)

        for i in range(5):
            wav = tmp_path / f"test_{i}.wav"
            make_sine_wav(wav, duration=0.2)
            save_speech_wav(
                wav, text=f"msg {i}", history_limit=3,
                history_dir=hist_dir, db_path=db,
            )

        history = get_speech_history(limit=10, db_path=db)
        assert [h["text"] for h in history] == ["msg 4", "msg 3", "msg 2"]
        on_disk = sorted(p.name for p in hist_dir.glob("*.wav"))
        assert on_disk == sorted(h["file_name"] for h in history)

    def test_missing_wav_returns_none(self, tmp_path):
        result = save_speech_wav(
            tmp_path / "nonexistent.wav",
            history_dir=tmp_path / "hist", db_path=tmp_path / "db",
        )
        assert result is None

    def test_preserves_original(self, tmp_path):
        """Original WAV is not moved, only copied."""
        hist_dir = tmp_path / "history"
        db = tmp_path / "analysis.db"
        wav = tmp_path / "original.wav"
        make_sine_wav(wav, duration=0.3)

        save_speech_wav(wav, history_dir=hist_dir, db_path=db)
        assert wav.exists()  # Original still there

    def test_sidecar_holds_the_full_text_and_the_row_fields(self, tmp_path):
        hist_dir = tmp_path / "history"
        db = tmp_path / "analysis.db"
        wav = tmp_path / "long.wav"
        make_sine_wav(wav, duration=0.3)
        long_text = " ".join(f"sentence {i} of the reply." for i in range(60))
        assert len(long_text) > 500

        result = save_speech_wav(
            wav, session_id="sess-1", project="proj", persona="claude-prime",
            text=long_text, speed=1.5, history_dir=hist_dir, db_path=db,
            ledger_id="ledger-42",
        )
        assert result is not None
        sidecar = hist_dir / (result.stem + ".json")
        assert sidecar.exists()

        (row,) = get_speech_history(limit=10, db_path=db)
        record = json.loads(sidecar.read_text(encoding="utf-8"))
        assert record == {
            "id": "ledger-42",
            "session_id": "sess-1",
            "project": "proj",
            "persona": "claude-prime",
            "text": long_text,
            "created_at": row["created_at"],
            "duration_seconds": row["duration_seconds"],
            "wav": result.name,
        }
        assert row["text"] == long_text[:500]  # the row keeps the cut; the sidecar does not
        assert row["file_name"] == result.name
        # Only the WAV and its sidecar: the temp file was renamed away
        assert sorted(p.name for p in hist_dir.iterdir()) == sorted(
            [result.name, sidecar.name]
        )

    def test_prune_removes_the_sidecar_with_its_wav(self, tmp_path):
        hist_dir = tmp_path / "history"
        db = tmp_path / "analysis.db"
        saved = []
        for i in range(4):
            wav = tmp_path / f"prune_{i}.wav"
            make_sine_wav(wav, duration=0.2)
            saved.append(save_speech_wav(
                wav, text=f"msg {i}", history_limit=2,
                history_dir=hist_dir, db_path=db,
            ))

        assert all(path is not None for path in saved)
        kept = [path for path in saved[2:] if path is not None]
        pruned = [path for path in saved[:2] if path is not None]
        for path in pruned:
            assert not path.exists()
            assert not (hist_dir / (path.stem + ".json")).exists()
        expected = []
        for path in kept:
            assert path.exists()
            assert (hist_dir / (path.stem + ".json")).exists()
            expected += [path.name, path.stem + ".json"]
        assert sorted(p.name for p in hist_dir.iterdir()) == sorted(expected)

    def test_orphans_older_than_grace_go_and_fresh_ones_stay(self, tmp_path):
        hist_dir = tmp_path / "history"
        hist_dir.mkdir()
        db = tmp_path / "analysis.db"
        old = time.time() - 120  # past the 60 s grace
        orphans = {
            "old_wav": hist_dir / "tts-1000.000-gone.wav",
            "old_json": hist_dir / "tts-1000.000-gone.json",
            "old_tmp": hist_dir / ".tts-1000.000-gone.json.abcd1234.tmp",
            "fresh_wav": hist_dir / "tts-2000.000-new.wav",
            "fresh_json": hist_dir / "tts-2000.000-new.json",
        }
        for path in orphans.values():
            path.write_bytes(b"orphan")
        for key in ("old_wav", "old_json", "old_tmp"):
            os.utime(orphans[key], (old, old))

        wav = tmp_path / "live.wav"
        make_sine_wav(wav, duration=0.2)
        live = save_speech_wav(wav, text="live", history_dir=hist_dir, db_path=db)
        assert live is not None

        for key in ("old_wav", "old_json", "old_tmp"):
            assert not orphans[key].exists(), key
        for key in ("fresh_wav", "fresh_json"):
            assert orphans[key].exists(), key
        assert live.exists()
        assert (hist_dir / (live.stem + ".json")).exists()

    def test_failed_insert_leaves_no_wav(self, tmp_path, monkeypatch):
        hist_dir = tmp_path / "history"
        db = tmp_path / "analysis.db"
        real_conn = _init_speech_history_db(db)

        class InsertRefused:
            """A connection whose INSERT raises, as a locked or full database does."""

            def execute(self, sql, params=()):
                if sql.lstrip().upper().startswith("INSERT"):
                    raise sqlite3.OperationalError("disk I/O error (test)")
                return real_conn.execute(sql, params)

            def commit(self):
                real_conn.commit()

            def close(self):
                real_conn.close()

        monkeypatch.setattr(
            "claude_code_tts.handy._init_speech_history_db",
            lambda path: InsertRefused(),
        )
        wav = tmp_path / "refused.wav"
        make_sine_wav(wav, duration=0.2)

        result = save_speech_wav(wav, text="no row", history_dir=hist_dir, db_path=db)
        assert result is None
        assert wav.exists()  # the source is never touched
        assert list(hist_dir.iterdir()) == []  # no copy, no sidecar, no reservation

    def test_sidecar_write_failure_keeps_the_save(self, tmp_path, monkeypatch):
        hist_dir = tmp_path / "history"
        db = tmp_path / "analysis.db"

        def refuse(src, dst):
            raise OSError("disk full (test)")

        monkeypatch.setattr("claude_code_tts.handy.os.replace", refuse)
        wav = tmp_path / "sidecar.wav"
        make_sine_wav(wav, duration=0.2)

        result = save_speech_wav(
            wav, text="kept anyway", history_dir=hist_dir, db_path=db,
        )
        assert result is not None
        assert result.exists()
        assert [h["text"] for h in get_speech_history(limit=10, db_path=db)] == ["kept anyway"]
        assert [p.name for p in hist_dir.iterdir()] == [result.name]  # temp cleaned up


class TestReadPCMSamples:
    def test_reads_16bit_mono(self, tmp_path):
        wav = tmp_path / "test.wav"
        make_sine_wav(wav, duration=0.1, sample_rate=16000)
        samples, rate = _read_pcm_samples(wav)
        assert rate == 16000
        assert len(samples) == 1600  # 0.1s * 16000

    def test_normalized_range(self, tmp_path):
        wav = tmp_path / "test.wav"
        make_sine_wav(wav, duration=0.1, amplitude=1.0)
        samples, _ = _read_pcm_samples(wav)
        assert all(-1.0 <= s <= 1.0 for s in samples)


class TestAnalyzerStartDoesNotBlock:
    """The recordings backlog is analyzed on the analyzer's thread, not the daemon's (9.33.2)."""

    def test_start_returns_before_the_backlog_is_analyzed(self, tmp_path, monkeypatch):
        import threading
        import time

        import claude_code_tts.handy as handy_mod
        from claude_code_tts.handy import AnalyzerThread

        rec = tmp_path / "recordings"
        rec.mkdir()
        for i in range(3):
            (rec / f"r{i}.wav").write_bytes(b"RIFF")
        analyzed: list[str] = []
        gate = threading.Event()

        def slow_analyze(path):
            gate.wait(5)
            analyzed.append(path.name)
            return None

        monkeypatch.setattr(handy_mod, "analyze_recording", slow_analyze)
        t = AnalyzerThread(log_fn=lambda *a, **k: None, recordings_dir=rec,
                           db_path=tmp_path / "a.db", poll_interval=0.05)
        t0 = time.monotonic()
        assert t.start() is True
        assert time.monotonic() - t0 < 1.0, "start waited on the backlog"
        assert analyzed == []
        gate.set()
        deadline = time.monotonic() + 5
        while len(analyzed) < 3 and time.monotonic() < deadline:
            time.sleep(0.05)
        t.stop()
        assert sorted(analyzed) == ["r0.wav", "r1.wav", "r2.wav"]


class TestRecordingSavedAt:
    def test_handy_name_is_the_stop_epoch(self, tmp_path):
        from claude_code_tts.handy import recording_saved_at

        assert recording_saved_at(tmp_path / "handy-1790976116.wav") == 1790976116.0

    def test_other_names_fall_back_to_mtime_and_a_missing_file_is_zero(self, tmp_path):
        import os

        from claude_code_tts.handy import recording_saved_at

        p = tmp_path / "r0.wav"
        p.write_bytes(b"RIFF")
        os.utime(p, (1_700_000_000, 1_700_000_000))
        assert recording_saved_at(p) == 1_700_000_000.0
        assert recording_saved_at(tmp_path / "gone.wav") == 0.0


class TestAnalyzedTimestamp:
    """A recording that has left Handy's history still gets its own time, never 0."""

    def test_no_history_row_takes_the_names_epoch(self, tmp_path, monkeypatch):
        from claude_code_tts import handy as handy_mod

        monkeypatch.setattr(handy_mod, "HANDY_HISTORY_DB", tmp_path / "no-history.db")
        wav = tmp_path / "handy-1790976116.wav"
        make_sine_wav(wav, duration=0.5)
        result = handy_mod.analyze_recording(wav)
        assert result is not None
        assert result.timestamp == 1790976116

    def test_a_history_row_still_wins(self, tmp_path, monkeypatch):
        from claude_code_tts import handy as handy_mod

        db = tmp_path / "history.db"
        conn = sqlite3.connect(db)
        conn.execute(
            "CREATE TABLE transcription_history (file_name TEXT, timestamp INTEGER, transcription_text TEXT)"
        )
        conn.execute("INSERT INTO transcription_history VALUES ('handy-1790976116.wav', 1790976110, 'hi')")
        conn.commit()
        conn.close()
        monkeypatch.setattr(handy_mod, "HANDY_HISTORY_DB", db)
        wav = tmp_path / "handy-1790976116.wav"
        make_sine_wav(wav, duration=0.5)
        result = handy_mod.analyze_recording(wav)
        assert result is not None
        assert (result.timestamp, result.transcript) == (1790976110, "hi")

