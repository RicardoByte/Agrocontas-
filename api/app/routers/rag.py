"""
Router da 3ª Etapa — Consulta Inteligente ao Banco de Dados com RAG
- RAG Simples (busca lexical / TF-IDF + resposta elaborada por LLM)
- RAG Embeddings (busca semântica vetorial + resposta elaborada por LLM)
"""
import logging
from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.models.schemas import RagQueryRequest, RagQueryResponse
from app.services.gemini_service import GeminiUnavailableError
from app.services.rag_service import RagService, get_rag_service

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/rag", tags=["3ª Etapa — Consulta com RAG"])


@router.post(
    "/query",
    response_model=RagQueryResponse,
    summary="Consulta o banco de dados usando RAG (Simples ou Embeddings)",
    status_code=status.HTTP_200_OK,
)
async def query_rag(
    payload: RagQueryRequest,
    db: AsyncSession = Depends(get_db),
    rag_service: RagService = Depends(get_rag_service),
) -> RagQueryResponse:
    """
    Executa busca RAG sobre os dados persistidos (Movimentos, Parcelas,
    Pessoas e Classificações) e elabora resposta em linguagem natural com LLM.

    - `mode="simples"`: recuperação lexical (TF-IDF + correspondência de termos).
    - `mode="embeddings"`: recuperação semântica vetorial (Gemini Embeddings + cosseno).
    """
    try:
        return await rag_service.query(
            db=db,
            question=payload.question.strip(),
            mode=payload.mode,
            top_k=payload.top_k,
        )
    except GeminiUnavailableError as exc:
        logger.warning("Serviço Gemini indisponível para RAG: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except RuntimeError as exc:
        logger.error("Erro ao executar consulta RAG: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=str(exc),
        ) from exc
