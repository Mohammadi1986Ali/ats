from job_hire_ai.ai.job_analysis import JobAnalysisService
from job_hire_ai.ai.ollama_provider import OllamaProvider
from job_hire_ai.ai.settings import OllamaSettings, selected_model_profile
from job_hire_ai.database.session import Database
from job_hire_ai.services.application_service import ApplicationService
from job_hire_ai.services.candidate_profile_service import CandidateProfileService
from job_hire_ai.services.candidate_scoring_service import CandidateScoringService
from job_hire_ai.services.candidate_service import CandidateService
from job_hire_ai.services.criteria_service import CriteriaService
from job_hire_ai.services.cv_analysis_service import CVAnalysisService
from job_hire_ai.services.dashboard_service import DashboardService
from job_hire_ai.services.document_service import DocumentService
from job_hire_ai.services.embedding_service import LocalEmbedder
from job_hire_ai.services.evidence_review_service import EvidenceReviewService
from job_hire_ai.services.hr_score_service import HRScoreService
from job_hire_ai.services.jd_review_service import JDReviewService
from job_hire_ai.services.job_matching_service import JobMatchingService
from job_hire_ai.services.llama_scoring_service import LlamaScoringService, scoring_model_settings
from job_hire_ai.services.pipeline_service import PipelineService
from job_hire_ai.services.selection_deletion_service import SelectionDeletionService
from job_hire_ai.services.semantic_matching_service import SemanticMatchingService
from job_hire_ai.services.semantic_search_service import SemanticSearchService
from job_hire_ai.services.vacancy_service import VacancyService
from job_hire_ai.settings import Settings
from job_hire_ai.storage import LocalStorage


class Runtime:
    def __init__(self, settings: Settings):
        settings.directory.mkdir(parents=True, exist_ok=True)
        self.db = Database(settings.database_url)
        self.storage = LocalStorage(settings.directory / "uploads", settings.max_file_mb * 1024**2)
        self.vacancies = VacancyService(self.db)
        self.candidates = CandidateService(self.db)
        self.applications = ApplicationService(self.db, self.storage)
        self.documents = DocumentService(self.db, self.storage)
        self.deletion = SelectionDeletionService(self.db, self.storage)
        self.pipeline = PipelineService(
            self.db, self.documents, settings.directory,
            embeddings_enabled=settings.embeddings_enabled,
            embedding_model=settings.embedding_model,
            embedding_base_url=settings.embedding_base_url,
        )
        self.semantic_search = SemanticSearchService(
            self.db, LocalEmbedder(settings.embedding_base_url, settings.embedding_model),
        )
        self.job_matching = JobMatchingService(self.db)
        self.semantic_matching = SemanticMatchingService(self.db, settings.embedding_model)
        self.candidate_scoring = CandidateScoringService(self.db)
        self.dashboard = DashboardService(self.db)
        self.criteria = CriteriaService(self.db)
        profile = selected_model_profile(settings.directory)
        self.ollama_settings = OllamaSettings.for_profile(profile)
        self.provider = OllamaProvider(self.ollama_settings)
        self.llama_scoring = LlamaScoringService(
            self.db, OllamaProvider(scoring_model_settings(settings.llama_scoring_model))
        )
        self.job_analysis = JobAnalysisService(self.db, self.provider, self.ollama_settings)
        self.profiles = CandidateProfileService(self.db)
        self.evidence_reviews = EvidenceReviewService(self.db, self.profiles)
        self.jd_reviews = JDReviewService(self.db, self.profiles, self.llama_scoring)
        self.hr_scores = HRScoreService(self.db, settings.llama_scoring_model)
        self.cv_analysis = CVAnalysisService(
            self.db,
            self.documents,
            self.provider,
            self.ollama_settings,
            settings.directory / "cv-worker.lock",
        )
