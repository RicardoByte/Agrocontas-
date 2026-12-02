"""
Serviço de Consulta Inteligente com RAG (3ª Etapa — AgroContas).

Implementa duas estratégias de recuperação sobre o Banco de Dados:
1. RAG Simples (Lexical / TF-IDF): tokenização, remoção de stopwords,
   normalização de acentos e pontuação por relevância lexical + bônus em título.
2. RAG Embeddings (Semântico Vetorial): geração de embeddings via Gemini
   (com cache por hash de conteúdo) e busca por similaridade de cosseno.

Em ambos os modos, os registros recuperados são enviados à LLM (Gemini)
para elaboração de uma resposta em linguagem natural fundamentada nos dados.
"""
import hashlib
import logging
import math
import re
import time
import unicodedata
from dataclasses import dataclass, field
from typing import Literal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.models.db_models import (
    Classificacao,
    MovimentoClassificacao,
    MovimentoContas,
    Pessoa,
)
from app.models.schemas import RagDocumentResult, RagQueryResponse
from app.services.gemini_service import (
    GeminiService,
    GeminiUnavailableError,
    get_gemini_service,
)

logger = logging.getLogger(__name__)

_PT_STOPWORDS = {
    "a", "ao", "aos", "as", "com", "como", "da", "das", "de", "do", "dos",
    "e", "em", "entre", "era", "esse", "esta", "este", "foi", "ha", "isso",
    "isto", "ja", "ma", "mais", "mas", "me", "meu", "minha", "na", "nas",
    "no", "nos", "o", "os", "ou", "para", "pela", "pelas", "pelo", "pelos",
    "por", "quais", "qual", "quando", "quanto", "quantos", "quantas", "que",
    "quem", "sao", "se", "sem", "ser", "seu", "sua", "sobre", "tambem",
    "tem", "tenho", "ter", "teu", "um", "uma", "umas", "uns", "vai", "voce",
}


@dataclass
class IndexedDoc:
    doc_id: str
    source: str
    record_id: int
    title: str
    content: str
    matched_terms: list[str] = field(default_factory=list)
    score: float = 0.0

    @property
    def full_text(self) -> str:
        return f"{self.title}\n{self.content}"


# Cache em memória de embeddings: doc_id -> (content_hash, vector, embedding_model)
_EMBEDDING_CACHE: dict[str, tuple[str, list[float], str]] = {}


def _normalize_text(text: str) -> str:
    """Remove acentos e converte para minúsculas."""
    nfkd = unicodedata.normalize("NFKD", text or "")
    without_accents = "".join(c for c in nfkd if not unicodedata.combining(c))
    return without_accents.lower()


def _tokenize(text: str) -> list[str]:
    """Tokeniza texto normalizado removendo stopwords e tokens muito curtos."""
    normalized = _normalize_text(text)
    tokens = re.findall(r"[a-z0-9_./-]+", normalized)
    return [t for t in tokens if len(t) >= 2 and t not in _PT_STOPWORDS]


def _cosine_similarity(vec_a: list[float], vec_b: list[float]) -> float:
    """Calcula similaridade de cosseno entre dois vetores."""
    if not vec_a or not vec_b or len(vec_a) != len(vec_b):
        return 0.0
    dot = sum(a * b for a, b in zip(vec_a, vec_b))
    norm_a = math.sqrt(sum(a * a for a in vec_a))
    norm_b = math.sqrt(sum(b * b for b in vec_b))
    if norm_a == 0.0 or norm_b == 0.0:
        return 0.0
    return dot / (norm_a * norm_b)


def _format_brl(value: object) -> str:
    try:
        num = float(value or 0)
        return f"R$ {num:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")
    except (TypeError, ValueError):
        return f"R$ {value}"


class RagService:
    """Orquestra indexação do banco, recuperação (Simples/Embeddings) e geração com LLM."""

    async def query(
        self,
        db: AsyncSession,
        question: str,
        mode: Literal["simples", "embeddings"],
        top_k: int = 6,
    ) -> RagQueryResponse:
        started_at = time.perf_counter()

        docs, db_summary = await self._load_database_documents(db)
        total_indexed = len(docs)

        if total_indexed == 0:
            elapsed = round((time.perf_counter() - started_at) * 1000, 2)
            return RagQueryResponse(
                question=question,
                mode=mode,
                answer="O banco de dados ainda não possui registros cadastrados para consulta.",
                documents=[],
                total_indexed=0,
                retrieved_count=0,
                execution_time_ms=elapsed,
                llm_model="N/A",
                embedding_model=None,
                used_fallback_answer=True,
            )

        gemini: GeminiService | None = None
        try:
            gemini = get_gemini_service()
        except Exception as exc:
            logger.warning("GeminiService indisponível no momento: %s", exc)

        embedding_model: str | None = None

        if mode == "simples":
            retrieved = self._retrieve_simple(docs, question, top_k)
        else:
            if gemini is None:
                raise GeminiUnavailableError(
                    "GEMINI_API_KEY não configurada. Configure api/.env para usar o RAG com Embeddings."
                )
            retrieved, embedding_model = await self._retrieve_embeddings(
                docs, question, top_k, gemini
            )

        llm_model = gemini.model if gemini else "fallback-local"
        used_fallback = False

        if gemini is not None:
            try:
                answer, llm_model = await self._elaborate_answer(
                    gemini=gemini,
                    question=question,
                    mode=mode,
                    documents=retrieved,
                    db_summary=db_summary,
                )
            except (GeminiUnavailableError, RuntimeError, Exception) as exc:
                logger.warning("Fallback na elaboração da resposta LLM: %s", exc)
                answer = self._build_fallback_answer(question, mode, retrieved, db_summary)
                llm_model = "fallback-local"
                used_fallback = True
        else:
            answer = self._build_fallback_answer(question, mode, retrieved, db_summary)
            used_fallback = True

        elapsed = round((time.perf_counter() - started_at) * 1000, 2)

        return RagQueryResponse(
            question=question,
            mode=mode,
            answer=answer,
            documents=[
                RagDocumentResult(
                    doc_id=d.doc_id,
                    source=d.source,
                    record_id=d.record_id,
                    title=d.title,
                    content=d.content,
                    score=round(d.score, 4),
                    matched_terms=d.matched_terms,
                )
                for d in retrieved
            ],
            total_indexed=total_indexed,
            retrieved_count=len(retrieved),
            execution_time_ms=elapsed,
            llm_model=llm_model,
            embedding_model=embedding_model,
            used_fallback_answer=used_fallback,
        )

    async def _load_database_documents(
        self, db: AsyncSession
    ) -> tuple[list[IndexedDoc], str]:
        """Carrega registros do SQLite/PostgreSQL e os converte em documentos textuais."""
        docs: list[IndexedDoc] = []

        # 1. Movimentos de Contas (com relacionamentos)
        mov_stmt = (
            select(MovimentoContas)
            .options(
                selectinload(MovimentoContas.fornecedor),
                selectinload(MovimentoContas.faturado),
                selectinload(MovimentoContas.cliente),
                selectinload(MovimentoContas.classificacoes).selectinload(
                    MovimentoClassificacao.classificacao
                ),
                selectinload(MovimentoContas.parcelas),
            )
            .order_by(MovimentoContas.id.desc())
        )
        movimentos = (await db.execute(mov_stmt)).scalars().all()

        total_apagar = 0.0
        total_areceber = 0.0
        total_pendente = 0.0

        for m in movimentos:
            valor_num = float(m.valor_total or 0)
            if m.ativo:
                if m.tipo == "APAGAR":
                    total_apagar += valor_num
                elif m.tipo == "ARECEBER":
                    total_areceber += valor_num
                if m.status in ("ABERTO", "PENDENTE"):
                    total_pendente += valor_num

            fornecedor_str = (
                f"{m.fornecedor.razao_social} ({m.fornecedor.cpf_cnpj or 'S/N'})"
                if m.fornecedor
                else "Não informado"
            )
            faturado_str = (
                f"{m.faturado.razao_social} ({m.faturado.cpf_cnpj or 'S/N'})"
                if m.faturado
                else "Não informado"
            )
            cliente_str = (
                f"{m.cliente.razao_social} ({m.cliente.cpf_cnpj or 'S/N'})"
                if m.cliente
                else None
            )

            classif_parts = [
                f"{mc.classificacao.descricao} ({mc.classificacao.tipo}: {_format_brl(mc.valor)})"
                for mc in (m.classificacoes or [])
                if mc.classificacao
            ]
            parcela_parts = [
                f"Parcela {p.identificacao} (#{p.numero_parcela}) vence {p.data_vencimento} no valor de {_format_brl(p.valor)} [{p.status}]"
                for p in (m.parcelas or [])
            ]

            tipo_legivel = "Conta a Pagar (Despesa)" if m.tipo == "APAGAR" else "Conta a Receber (Receita)"
            doc_ref = f"NF/Doc {m.numero_documento or 'S/N'}"
            if m.serie:
                doc_ref += f" Série {m.serie}"

            lines = [
                f"Tipo: {tipo_legivel} | Status: {m.status} | Origem: {m.origem} | Ativo: {'Sim' if m.ativo else 'Inativo'}",
                f"Documento: {doc_ref} | Data de Emissão: {m.data_emissao or 'N/A'} | Valor Total: {_format_brl(m.valor_total)}",
                f"Fornecedor: {fornecedor_str} | Faturado/Produtor: {faturado_str}",
            ]
            if cliente_str:
                lines.append(f"Cliente: {cliente_str}")
            if m.chave_acesso:
                lines.append(f"Chave de Acesso NF-e: {m.chave_acesso}")
            if classif_parts:
                lines.append(f"Classificações: {'; '.join(classif_parts)}")
            if parcela_parts:
                lines.append(f"Parcelas: {'; '.join(parcela_parts)}")
            if m.observacao:
                lines.append(f"Observação: {m.observacao}")

            docs.append(
                IndexedDoc(
                    doc_id=f"movimento:{m.id}",
                    source="movimento",
                    record_id=m.id,
                    title=f"Movimento #{m.id} — {tipo_legivel} ({doc_ref}) — {_format_brl(m.valor_total)}",
                    content="\n".join(lines),
                )
            )

        # 2. Pessoas
        pessoas = (await db.execute(select(Pessoa).order_by(Pessoa.id))).scalars().all()
        for p in pessoas:
            lines = [
                f"Nome/Razão Social: {p.razao_social} | Tipo: {p.tipo} | Ativo: {'Sim' if p.ativo else 'Inativo'}",
                f"CPF/CNPJ: {p.cpf_cnpj or 'Não informado'} | IE: {p.inscricao_estadual or 'N/A'}",
                f"Endereço: {p.endereco or 'Não informado'} | Telefone: {p.telefone or 'Não informado'}",
            ]
            if p.apelido:
                lines.append(f"Apelido/Nome Fantasia: {p.apelido}")
            docs.append(
                IndexedDoc(
                    doc_id=f"pessoa:{p.id}",
                    source="pessoa",
                    record_id=p.id,
                    title=f"Pessoa #{p.id} — {p.razao_social} ({p.tipo})",
                    content="\n".join(lines),
                )
            )

        # 3. Classificações
        classificacoes = (
            await db.execute(select(Classificacao).order_by(Classificacao.id))
        ).scalars().all()
        for c in classificacoes:
            docs.append(
                IndexedDoc(
                    doc_id=f"classificacao:{c.id}",
                    source="classificacao",
                    record_id=c.id,
                    title=f"Classificação #{c.id} — {c.descricao} ({c.tipo})",
                    content=(
                        f"Categoria financeira do tipo {c.tipo}: {c.descricao}. "
                        f"Status: {'Ativa' if c.ativo else 'Inativa'}."
                    ),
                )
            )

        summary = (
            f"Resumo geral do Banco de Dados AgroContas: "
            f"{len(movimentos)} movimentos financeiros, {len(pessoas)} pessoas cadastradas, "
            f"{len(classificacoes)} classificações. "
            f"Total ativo a Pagar: {_format_brl(total_apagar)} | "
            f"Total ativo a Receber: {_format_brl(total_areceber)} | "
            f"Total em aberto/pendente: {_format_brl(total_pendente)}."
        )
        return docs, summary

    def _retrieve_simple(
        self, docs: list[IndexedDoc], question: str, top_k: int
    ) -> list[IndexedDoc]:
        """Recuperação lexical TF-IDF com boost de título e correspondência exata."""
        query_tokens = _tokenize(question)
        norm_question = _normalize_text(question)
        total_docs = len(docs)

        # Frequência documental (DF) por termo da consulta
        doc_tokens_map: dict[str, tuple[list[str], list[str]]] = {}
        df: dict[str, int] = {t: 0 for t in set(query_tokens)}

        for doc in docs:
            title_tokens = _tokenize(doc.title)
            body_tokens = _tokenize(doc.content)
            all_tokens = title_tokens + body_tokens
            doc_tokens_map[doc.doc_id] = (title_tokens, all_tokens)
            unique_doc_tokens = set(all_tokens)
            for t in df:
                if t in unique_doc_tokens:
                    df[t] += 1

        scored: list[IndexedDoc] = []
        for doc in docs:
            title_tokens, all_tokens = doc_tokens_map[doc.doc_id]
            if not all_tokens:
                continue

            score = 0.0
            matched: list[str] = []

            for term in set(query_tokens):
                tf_body = all_tokens.count(term)
                tf_title = title_tokens.count(term)
                # Suporte a prefixo/substring para termos parciais (ex: "soja", "manutenc")
                partial_hits = sum(1 for tok in all_tokens if term in tok and tok != term)

                if tf_body > 0 or partial_hits > 0:
                    idf = math.log((total_docs + 1) / (df.get(term, 0) + 1)) + 1.0
                    term_score = (tf_body + 1.5 * tf_title + 0.4 * partial_hits) * idf
                    score += term_score
                    matched.append(term)

            # Bônus se a frase inteira aparecer normalizada
            norm_full = _normalize_text(doc.full_text)
            if len(norm_question) >= 4 and norm_question in norm_full:
                score += 5.0

            if score > 0:
                doc.score = score
                doc.matched_terms = matched
                scored.append(doc)

        scored.sort(key=lambda d: d.score, reverse=True)

        # Se nenhum termo lexical bateu (pergunta muito genérica), retorna os registros mais relevantes
        if not scored:
            fallback = docs[:top_k]
            for d in fallback:
                d.score = 0.1
                d.matched_terms = []
            return fallback

        return scored[:top_k]

    async def _retrieve_embeddings(
        self,
        docs: list[IndexedDoc],
        question: str,
        top_k: int,
        gemini: GeminiService,
    ) -> tuple[list[IndexedDoc], str]:
        """Recuperação semântica vetorial via Embeddings Gemini + Similaridade de Cosseno."""
        to_embed_docs: list[IndexedDoc] = []
        to_embed_texts: list[str] = []
        embedding_model_used = gemini.embedding_models[0]

        for doc in docs:
            text = doc.full_text
            text_hash = hashlib.sha256(text.encode("utf-8")).hexdigest()
            cached = _EMBEDDING_CACHE.get(doc.doc_id)
            if cached and cached[0] == text_hash:
                embedding_model_used = cached[2]
            else:
                to_embed_docs.append(doc)
                to_embed_texts.append(text)

        if to_embed_texts:
            vectors, embedding_model_used = await gemini.embed_texts(
                to_embed_texts, task_type="RETRIEVAL_DOCUMENT"
            )
            for doc, vec in zip(to_embed_docs, vectors):
                text_hash = hashlib.sha256(doc.full_text.encode("utf-8")).hexdigest()
                _EMBEDDING_CACHE[doc.doc_id] = (text_hash, vec, embedding_model_used)

        query_vectors, embedding_model_used = await gemini.embed_texts(
            [question], task_type="RETRIEVAL_QUERY"
        )
        query_vec = query_vectors[0]

        scored: list[IndexedDoc] = []
        for doc in docs:
            cached = _EMBEDDING_CACHE.get(doc.doc_id)
            if not cached:
                continue
            sim = _cosine_similarity(query_vec, cached[1])
            doc.score = max(0.0, sim)
            doc.matched_terms = []
            scored.append(doc)

        scored.sort(key=lambda d: d.score, reverse=True)
        return scored[:top_k], embedding_model_used

    async def _elaborate_answer(
        self,
        gemini: GeminiService,
        question: str,
        mode: str,
        documents: list[IndexedDoc],
        db_summary: str,
    ) -> tuple[str, str]:
        """Envia o contexto recuperado para a LLM elaborar a resposta final."""
        context_blocks = []
        for idx, doc in enumerate(documents, start=1):
            context_blocks.append(
                f"[{idx}] ({doc.doc_id} | relevância={doc.score:.4f})\n{doc.title}\n{doc.content}"
            )
        context_text = "\n\n---\n\n".join(context_blocks)

        system_instruction = (
            "Você é o AgroContas AI, um assistente financeiro especialista em gestão do agronegócio. "
            "Responda em português brasileiro claro, objetivo e bem estruturado. "
            "Baseie-se EXCLUSIVAMENTE nos registros recuperados do banco de dados e no resumo fornecidos. "
            "Cite valores em Reais (R$), nomes de fornecedores/faturados, números de documentos e status com precisão. "
            "Se a informação solicitada não constar nos registros recuperados, informe claramente."
        )

        prompt = (
            f"Modo de busca utilizado: {'RAG Simples (Lexical/TF-IDF)' if mode == 'simples' else 'RAG Semântico (Embeddings)'}\n\n"
            f"{db_summary}\n\n"
            f"REGISTROS RECUPERADOS DO BANCO DE DADOS:\n{context_text}\n\n"
            f"PERGUNTA DO USUÁRIO:\n{question}\n\n"
            "Elabore uma resposta completa, clara e útil com base nesses dados:"
        )

        return await gemini.generate_text(prompt, system_instruction=system_instruction)

    @staticmethod
    def _build_fallback_answer(
        question: str,
        mode: str,
        documents: list[IndexedDoc],
        db_summary: str,
    ) -> str:
        """Resposta estruturada caso a chamada LLM esteja temporariamente indisponível."""
        mode_label = "RAG Simples (Lexical)" if mode == "simples" else "RAG Semântico (Embeddings)"
        lines = [
            f"Consulta realizada via **{mode_label}** para: *\"{question}\"*",
            "",
            db_summary,
            "",
            f"Foram encontrados **{len(documents)}** registros mais relevantes:",
        ]
        for doc in documents:
            lines.append(f"- **{doc.title}** (score: `{doc.score:.4f}`)")
        return "\n".join(lines)


_rag_service_instance: RagService | None = None


def get_rag_service() -> RagService:
    global _rag_service_instance
    if _rag_service_instance is None:
        _rag_service_instance = RagService()
    return _rag_service_instance
