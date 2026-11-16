import json
import logging
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import Document, DocumentStatus
from app.services.adobe.client import AdobeClient
from app.services.precheck import validate_pdf_async

logger = logging.getLogger(__name__)


class OrchestratorError(Exception):
    pass


class DocumentNotFoundError(OrchestratorError):
    pass


class Orchestrator:
    def __init__(self, db: AsyncSession, adobe_client: AdobeClient | None = None) -> None:
        self.db = db
        self.adobe_client = adobe_client or AdobeClient()
        logger.info("Orchestrator initialized")

    async def process_document(self, document_id: str, input_path: str | Path | None = None) -> dict[str, str]:
        logger.info("Pipeline start: document_id=%s", document_id)
        document = await self._get_document(document_id)
        if input_path is None:
            raise OrchestratorError("input_path is required in OneDrive-only mode.")
        intake_path = Path(input_path)
        logger.info("Step fetch document: document_id=%s status=%s file=%s", document.id, document.status.value, intake_path)

        if not intake_path.exists():
            await self._set_status(document, DocumentStatus.FAILED)
            logger.error("Step file check failed: missing intake file for document_id=%s path=%s", document.id, intake_path)
            err = OrchestratorError("Input file not found in intake storage.")
            setattr(err, "failed_step", "fetch")
            raise err

        failed_step = "start"
        original_name = self._derive_original_name(document.filename, intake_path.name)
        base_name = Path(original_name).stem
        try:
            await self._set_status(document, DocumentStatus.PROCESSING)
            logger.info("Step status update: document_id=%s status=%s", document.id, DocumentStatus.PROCESSING.value)

            temp_path = intake_path.parent
            tagged_output_path = temp_path / f"{base_name}_tagged_pdf.pdf"
            report_output_path = temp_path / f"{base_name}_accessibility_report.json"
            xlsx_report_output_path = temp_path / f"{base_name}_tagged_report.xlsx"

            # Step 0: convert non-PDF to PDF.
            failed_step = "convert_to_pdf"
            pdf_path = intake_path
            if intake_path.suffix.lower() != ".pdf":
                logger.info("Step convert_to_pdf start: document_id=%s input=%s", document.id, intake_path)
                pdf_path = await self.adobe_client.convert_to_pdf_async(
                    intake_path,
                    output_dir=temp_path,
                )
            else:
                logger.info("Step convert_to_pdf skipped: document_id=%s input already pdf", document.id)
            logger.info("Step convert_to_pdf done: document_id=%s output=%s", document.id, pdf_path)

            failed_step = "precheck"
            precheck = await validate_pdf_async(pdf_path)
            if not precheck.get("valid", False):
                message = str(precheck.get("reason") or "PDF precheck failed.")
                logger.warning(
                    "Step precheck failed: document_id=%s type=%s reason=%s",
                    document.id,
                    precheck.get("type", ""),
                    message,
                )
                raise OrchestratorError(message)

            # Step 1: auto-tag.
            failed_step = "auto_tag"
            logger.info("Step auto_tag start: document_id=%s input=%s", document.id, pdf_path)
            generated_tagged_path, autotag_report_path = await self.adobe_client.auto_tag_async(
                pdf_path,
                output_dir=temp_path,
                report_dir=temp_path,
            )
            logger.info("Step auto_tag done: document_id=%s tagged_output=%s", document.id, generated_tagged_path)
            if generated_tagged_path != tagged_output_path:
                generated_tagged_path.replace(tagged_output_path)
            if autotag_report_path and autotag_report_path != xlsx_report_output_path:
                autotag_report_path.replace(xlsx_report_output_path)
            await self._set_status(document, DocumentStatus.TAGGED)
            logger.info("Step status update: document_id=%s status=%s", document.id, DocumentStatus.TAGGED.value)

            # Step 2: accessibility check.
            failed_step = "check_accessibility"
            logger.info("Step accessibility_check start: document_id=%s input=%s", document.id, tagged_output_path)
            generated_report_path = await self.adobe_client.check_accessibility_async(
                tagged_output_path,
                report_dir=temp_path,
            )
            if generated_report_path != report_output_path:
                generated_report_path.replace(report_output_path)
            logger.info("Step accessibility_check done: document_id=%s report_output=%s", document.id, report_output_path)
            await self._set_status(document, DocumentStatus.CHECKED)
            logger.info("Step status update: document_id=%s status=%s", document.id, DocumentStatus.CHECKED.value)
            logger.info(
                "Pipeline output paths: tagged_pdf=%s report_json=%s report_xlsx=%s",
                tagged_output_path,
                report_output_path,
                xlsx_report_output_path,
            )

            # Step 3: completed.
            await self._set_status(document, DocumentStatus.COMPLETED)
            logger.info("Step status update: document_id=%s status=%s", document.id, DocumentStatus.COMPLETED.value)
            logger.info("Pipeline completed: document_id=%s", document.id)
            return {
                "document_id": document.id,
                "status": DocumentStatus.COMPLETED.value,
                "tagged_pdf_path": str(tagged_output_path),
                "report_path": str(report_output_path),
                "autotag_report_path": str(xlsx_report_output_path) if xlsx_report_output_path.exists() else "",
                "processed_original_path": "",
            }
        except Exception as exc:
            await self._set_status(document, DocumentStatus.FAILED)
            logger.exception("Pipeline failed: document_id=%s", document.id)
            if isinstance(exc, OrchestratorError) and exc.__cause__ is None:
                # Raised directly by our own code above (e.g. the precheck failure at
                # "raise OrchestratorError(message)"), not wrapping some other exception.
                # Its message is already one of the short, fixed, user-safe strings in
                # PRECHECK_MESSAGES or similar — never a raw path or internal detail — so
                # it's safe to return to the client as-is, unlike the branch below.
                client_message = str(exc) or "Document processing failed."
                self._log_error(original_name=original_name, failed_step=failed_step, error=client_message)
            else:
                root = exc
                while getattr(root, "__cause__", None) is not None:
                    root = root.__cause__
                root_reason = str(root) or str(exc) or "Document processing failed."
                error_code = AdobeClient.extract_error_code(root_reason)
                # root_reason can include server-side details (e.g. a filesystem path) when
                # it isn't a recognized Adobe error code — log the full detail, but never
                # return it to the client.
                client_message = (
                    error_code if error_code != "ADOBE_API_ERROR"
                    else "Document processing failed. See the server log for details."
                )
                self._log_error(original_name=original_name, failed_step=failed_step, error=root_reason)
            err = OrchestratorError(client_message)
            setattr(err, "failed_step", failed_step)
            setattr(err, "failure_reason", client_message)
            setattr(err, "failed_destination", "")
            raise err from exc

    async def _get_document(self, document_id: str) -> Document:
        document = (await self.db.execute(select(Document).where(Document.id == document_id))).scalars().first()
        if not document:
            logger.warning("Document lookup failed: document_id=%s", document_id)
            raise DocumentNotFoundError(f"Document '{document_id}' was not found.")
        return document

    async def _set_status(self, document: Document, status: DocumentStatus) -> None:
        try:
            previous_status = document.status.value if document.status else "UNKNOWN"
            document.status = status
            self.db.add(document)
            await self.db.commit()
            await self.db.refresh(document)
            logger.info(
                "Status transition: document_id=%s from=%s to=%s",
                document.id,
                previous_status,
                status.value,
            )
        except SQLAlchemyError as exc:
            await self.db.rollback()
            raise OrchestratorError(
                f"Failed to update document status to '{status.value}'."
            ) from exc

    @staticmethod
    def _derive_original_name(stored_name: str, fallback_name: str) -> str:
        # Prefer fallback_name first because OneDrive flow stores source_id in
        # stored_name, while fallback_name is typically "<source_id>_<filename>".
        candidates = [Path(fallback_name).name, Path(stored_name).name]
        for candidate in candidates:
            if not candidate:
                continue
            parts = candidate.split("_", 1)
            if len(parts) == 2 and len(parts[0]) >= 8:
                return parts[1]
            return candidate
        return ""

    @staticmethod
    def _log_error(original_name: str, failed_step: str, error: str) -> None:
        payload = {
            "file": original_name,
            "failed_step": failed_step,
            "error": error,
        }
        logger.error("Pipeline failure details: %s", json.dumps(payload, ensure_ascii=True))
