"""PII redaction with Microsoft Presidio.
Emails, phone numbers and card numbers are replaced with placeholders like <EMAIL_ADDRESS>."""
import logging
from functools import lru_cache

ENTITIES = ["EMAIL_ADDRESS", "PHONE_NUMBER", "CREDIT_CARD"]


@lru_cache
def _engines():
    logging.getLogger("presidio-analyzer").setLevel(logging.ERROR)  # hide setup noise and warnings
    from presidio_analyzer import AnalyzerEngine
    from presidio_analyzer.nlp_engine import NlpEngineProvider
    from presidio_anonymizer import AnonymizerEngine

    nlp = NlpEngineProvider(nlp_configuration={
        "nlp_engine_name": "spacy",
        "models": [{"lang_code": "en", "model_name": "en_core_web_sm"}],
    }).create_engine()
    return AnalyzerEngine(nlp_engine=nlp, supported_languages=["en"]), AnonymizerEngine()


def redact(text: str) -> tuple[str, int]:
    """Return the text with PII replaced, and how many items were replaced."""
    analyzer, anonymizer = _engines()
    findings = analyzer.analyze(text=text, language="en", entities=ENTITIES)
    if not findings:
        return text, 0
    return anonymizer.anonymize(text=text, analyzer_results=findings).text, len(findings)