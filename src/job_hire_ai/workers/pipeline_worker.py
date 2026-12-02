"""Independent local text processing worker, started by the Streamlit app."""

import argparse
import logging
import sys
import threading
import time
from pathlib import Path

from job_hire_ai.ai.ollama_provider import OllamaProvider
from job_hire_ai.ai.settings import OllamaSettings, selected_model_profile
from job_hire_ai.database.session import Database
from job_hire_ai.errors import ATSError
from job_hire_ai.services.cv_analysis_service import CVAnalysisService
from job_hire_ai.services.document_service import DocumentService
from job_hire_ai.services.legacy_jd_activation import recover_legacy_jd_weights
from job_hire_ai.services.llama_scoring_service import LlamaScoringService, scoring_model_settings
from job_hire_ai.services.pipeline_service import PipelineService
from job_hire_ai.settings import Settings
from job_hire_ai.storage import LocalStorage
from job_hire_ai.workers.automatic_profile_recovery import (
    recover_legacy_profiles_once,
    recover_restored_profiles,
    upgrade_old_fast_profiles_once,
)
from job_hire_ai.workers.local_lock import WorkerBusyError, worker_lock


def profile_analyzer(db, documents, settings, profile):
    model_settings = OllamaSettings.for_profile(profile)
    if (
        model_settings.model in {"llama3.2:1b", "qwen2.5:0.5b"}
        and settings.automatic_profile_fast_mode
    ):
        model_settings = model_settings.model_copy(update={"cv_fast_mode_1b": True})
    return CVAnalysisService(
        db, documents, OllamaProvider(model_settings), model_settings,
        settings.directory / "cv-worker.lock",
    )


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--data-dir", type=Path, required=True)
    parser.add_argument("--stop-on-stdin-close", action="store_true")
    args = parser.parse_args()
    stop = threading.Event()
    if args.stop_on_stdin_close:
        def watch_parent():
            try:
                sys.stdin.buffer.read(1)
            finally:
                stop.set()

        threading.Thread(target=watch_parent, daemon=True).start()
    logging.basicConfig(level=logging.INFO)
    settings = Settings(data_dir=args.data_dir)
    db = Database(settings.database_url)
    storage = LocalStorage(settings.directory / "uploads", settings.max_file_mb * 1024**2)
    documents = DocumentService(db, storage)
    if settings.evidence_validation_enabled and not settings.profile_extraction_enabled:
        raise ATSError(
            "Automatic evidence validation requires ATS_PROFILE_EXTRACTION_ENABLED=true."
        )
    if settings.matching_enabled and not settings.evidence_validation_enabled:
        raise ATSError(
            "Automatic job matching requires ATS_EVIDENCE_VALIDATION_ENABLED=true."
        )
    if settings.scoring_enabled and not settings.matching_enabled:
        raise ATSError("Automatic scoring requires ATS_MATCHING_ENABLED=true.")
    analyzer = None
    active_profile = selected_model_profile(settings.directory)
    if settings.profile_extraction_enabled:
        if not settings.embeddings_enabled:
            raise ATSError("Automatic profile extraction requires ATS_EMBEDDINGS_ENABLED=true.")
        analyzer = profile_analyzer(db, documents, settings, active_profile)
    llama = (
        LlamaScoringService(
            db, OllamaProvider(scoring_model_settings(settings.llama_scoring_model))
        ) if settings.llama_scoring_enabled and settings.scoring_enabled else None
    )
    service = PipelineService(
        db, documents, settings.directory,
        embeddings_enabled=settings.embeddings_enabled,
        embedding_model=settings.embedding_model,
        embedding_base_url=settings.embedding_base_url,
        profile_extraction_enabled=settings.profile_extraction_enabled,
        profile_analyzer=analyzer,
        evidence_validation_enabled=settings.evidence_validation_enabled,
        matching_enabled=settings.matching_enabled,
        scoring_enabled=settings.scoring_enabled,
    )
    try:
        with worker_lock(settings.directory / "pipeline-text-worker.lock"):
            service.recover_interrupted()
            if llama is not None:
                interrupted = llama.recover_interrupted()
                retryable = llama.recover_outdated_failures()
                if interrupted or retryable:
                    logging.warning(
                        "Recovered %s interrupted and requeued %s obsolete "
                        "Llama failures for automatic scoring",
                        interrupted, retryable,
                    )
            if analyzer is not None:
                recover_restored_profiles(db, storage)
                if (
                    analyzer.settings.cv_fast_mode_1b
                    and analyzer.settings.cv_literal_fallback_enabled
                ):
                    upgrade_old_fast_profiles_once(db, settings.directory)
                recover_legacy_profiles_once(
                    db, settings.directory,
                    fallback_enabled=analyzer.settings.cv_literal_fallback_enabled,
                )
            if settings.matching_enabled and settings.scoring_enabled:
                recovered = recover_legacy_jd_weights(db)
                logging.info("Legacy JD weighting recovery: %s", recovered)
            logging.info("Automatic ATS worker started; Llama enabled=%s", llama is not None)
            last_jd_check = time.monotonic()
            steps_since_llama_check = 0
            while not stop.is_set():
                # An incomplete/blocked earlier stage must never prevent completed
                # CVs from receiving their model-based evidence score.
                # Check for Llama work at least once every five pipeline operations.
                steps_since_llama_check += 1
                if llama is not None and steps_since_llama_check >= 5:
                    steps_since_llama_check = 0
                    try:
                        document_id = llama.pending_document()
                        if document_id is not None:
                            logging.info("Starting Llama scoring for CV %s", document_id)
                            llama.evaluate(document_id)
                            logging.info("Llama scoring finished for CV %s", document_id)
                    except ATSError as exc:
                        logging.warning("Llama scoring failed: %s", exc)
                    except Exception:
                        logging.exception(
                            "Unexpected Llama scoring error; continuing ATS pipeline"
                        )

                processed = False
                try:
                    if analyzer is not None:
                        current_profile = selected_model_profile(settings.directory)
                        if current_profile != active_profile:
                            service.profile_analyzer = profile_analyzer(
                                db, documents, settings, current_profile,
                            )
                            active_profile = current_profile
                    processed = service.process_next()
                except Exception:
                    logging.exception("Unexpected pipeline error; recovering claimed stages")
                    service.recover_interrupted()
                if not processed:
                    # Existing completed CVs also get picked up after application
                    # restart even if no pipeline stage is pending.
                    if llama is not None:
                        try:
                            document_id = llama.pending_document()
                            if document_id is not None:
                                logging.info("Starting Llama scoring for CV %s", document_id)
                                llama.evaluate(document_id)
                                logging.info("Llama scoring finished for CV %s", document_id)
                                continue
                        except ATSError as exc:
                            logging.warning("Llama scoring failed: %s", exc)
                        except Exception:
                            logging.exception(
                                "Unexpected Llama scoring error; continuing ATS pipeline"
                            )

                if settings.matching_enabled and settings.scoring_enabled:
                    current = time.monotonic()
                    if current - last_jd_check >= 30:
                        last_jd_check = current
                        try:
                            outcomes = recover_legacy_jd_weights(db)
                            if outcomes:
                                logging.info("Automatic JD criteria recovery: %s", outcomes)
                        except Exception:
                            logging.exception("JD criteria recovery failed; worker continues")
                if not processed:
                    stop.wait(2)
    except WorkerBusyError as exc:
        # Another healthy worker owns the lock; extra startup instances simply exit.
        logging.info("CV text worker not started: %s", exc)
    finally:
        db.engine.dispose()


if __name__ == "__main__":
    main()
