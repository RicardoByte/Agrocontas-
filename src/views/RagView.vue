<script setup lang="ts">
import { ref, computed } from 'vue'
import { queryRag } from '@/services/api'
import type { RagMode, RagQueryResponse } from '@/types/models'

type UiRagMode = RagMode | 'comparar'

const question = ref('')
const selectedMode = ref<UiRagMode>('simples')
const topK = ref(6)
const isLoading = ref(false)
const errorMessage = ref<string | null>(null)

const simpleResult = ref<RagQueryResponse | null>(null)
const embeddingsResult = ref<RagQueryResponse | null>(null)

const suggestedQuestions = [
  'Quais contas a pagar estão pendentes ou em aberto?',
  'Quanto foi gasto com manutenção e operação?',
  'Quais fornecedores e faturados estão cadastrados no sistema?',
  'Faça um resumo financeiro das notas fiscais lançadas.',
]

const visibleResults = computed<RagQueryResponse[]>(() => {
  if (selectedMode.value === 'simples') {
    return simpleResult.value ? [simpleResult.value] : []
  }
  if (selectedMode.value === 'embeddings') {
    return embeddingsResult.value ? [embeddingsResult.value] : []
  }
  const list: RagQueryResponse[] = []
  if (simpleResult.value) list.push(simpleResult.value)
  if (embeddingsResult.value) list.push(embeddingsResult.value)
  return list
})

function useSuggestion(text: string) {
  question.value = text
}

async function handleSearch() {
  const q = question.value.trim()
  if (q.length < 2 || isLoading.value) return

  isLoading.value = true
  errorMessage.value = null

  try {
    if (selectedMode.value === 'simples') {
      embeddingsResult.value = null
      simpleResult.value = await queryRag({
        question: q,
        mode: 'simples',
        top_k: topK.value,
      })
    } else if (selectedMode.value === 'embeddings') {
      simpleResult.value = null
      embeddingsResult.value = await queryRag({
        question: q,
        mode: 'embeddings',
        top_k: topK.value,
      })
    } else {
      const [resSimple, resEmb] = await Promise.allSettled([
        queryRag({ question: q, mode: 'simples', top_k: topK.value }),
        queryRag({ question: q, mode: 'embeddings', top_k: topK.value }),
      ])

      simpleResult.value = resSimple.status === 'fulfilled' ? resSimple.value : null
      embeddingsResult.value = resEmb.status === 'fulfilled' ? resEmb.value : null

      const errors: string[] = []
      if (resSimple.status === 'rejected') {
        errors.push(`RAG Simples: ${resSimple.reason?.message ?? 'Erro desconhecido'}`)
      }
      if (resEmb.status === 'rejected') {
        errors.push(`RAG Embeddings: ${resEmb.reason?.message ?? 'Erro desconhecido'}`)
      }
      if (errors.length > 0) {
        errorMessage.value = errors.join(' | ')
      }
    }
  } catch (err) {
    errorMessage.value = err instanceof Error ? err.message : 'Erro ao executar consulta RAG'
  } finally {
    isLoading.value = false
  }
}

function handleKeydown(event: KeyboardEvent) {
  if (event.key === 'Enter' && !event.shiftKey) {
    event.preventDefault()
    handleSearch()
  }
}
</script>

<template>
  <div class="page-content">
    <div class="page-inner-header">
      <div class="page-breadcrumb">
        <RouterLink to="/">AGROCONTAS</RouterLink>
        <span class="breadcrumb-sep">/</span>
        <span>3ª ETAPA — CONSULTA INTELIGENTE (RAG)</span>
      </div>
      <div class="page-title-row">
        <div>
          <h1 class="page-title">CONSULTA INTELIGENTE COM RAG</h1>
          <p class="page-subtitle">
            Faça perguntas em linguagem natural sobre o Banco de Dados (Movimentos, Parcelas, Pessoas e Classificações)
            utilizando busca <strong>RAG Simples (Lexical)</strong> ou <strong>RAG Embeddings (Semântica)</strong> com resposta elaborada por LLM.
          </p>
        </div>
      </div>
    </div>

    <div class="page-body">
      <!-- Card de Consulta -->
      <section class="rag-query-card">
        <div class="rag-mode-bar">
          <div class="rag-mode-tabs">
            <button
              type="button"
              class="rag-mode-tab"
              :class="{ 'rag-mode-tab--active': selectedMode === 'simples' }"
              @click="selectedMode = 'simples'"
            >
              <span>RAG Simples</span>
              <span class="rag-mode-pill">LEXICAL / TF-IDF</span>
            </button>

            <button
              type="button"
              class="rag-mode-tab"
              :class="{ 'rag-mode-tab--active': selectedMode === 'embeddings' }"
              @click="selectedMode = 'embeddings'"
            >
              <span>RAG Embeddings</span>
              <span class="rag-mode-pill">SEMÂNTICO</span>
            </button>

            <button
              type="button"
              class="rag-mode-tab"
              :class="{ 'rag-mode-tab--active': selectedMode === 'comparar' }"
              @click="selectedMode = 'comparar'"
            >
              <span>Comparar Ambos</span>
              <span class="rag-mode-pill">LADO A LADO</span>
            </button>
          </div>

          <label class="rag-topk-control">
            <span>Contexto (Top-K):</span>
            <select v-model.number="topK" class="rag-topk-select">
              <option :value="3">3 registros</option>
              <option :value="6">6 registros</option>
              <option :value="10">10 registros</option>
            </select>
          </label>
        </div>

        <div class="rag-input-row">
          <textarea
            v-model="question"
            class="rag-textarea"
            placeholder="Digite sua pergunta sobre o banco de dados... Ex: Quais contas estão pendentes para Beltrano da Silva?"
            @keydown="handleKeydown"
          />
          <button
            type="button"
            class="rag-submit-btn"
            :disabled="isLoading || question.trim().length < 2"
            @click="handleSearch"
          >
            <span v-if="isLoading">Consultando IA...</span>
            <span v-else>Consultar com RAG</span>
          </button>
        </div>

        <div class="rag-suggestions">
          <span class="rag-suggestions-label">Sugestões:</span>
          <button
            v-for="item in suggestedQuestions"
            :key="item"
            type="button"
            class="rag-chip"
            @click="useSuggestion(item)"
          >
            {{ item }}
          </button>
        </div>
      </section>

      <!-- Alerta de Erro -->
      <div v-if="errorMessage" class="alert alert-error">
        {{ errorMessage }}
      </div>

      <!-- Resultados -->
      <section
        v-if="visibleResults.length > 0"
        class="rag-results-grid"
        :class="{ 'rag-results-grid--compare': selectedMode === 'comparar' && visibleResults.length > 1 }"
      >
        <article
          v-for="res in visibleResults"
          :key="res.mode"
          class="rag-result-panel"
        >
          <header class="rag-result-header">
            <div class="rag-result-title-group">
              <span
                class="rag-mode-badge"
                :class="res.mode === 'simples' ? 'rag-mode-badge--simples' : 'rag-mode-badge--embeddings'"
              >
                {{ res.mode === 'simples' ? 'RAG Simples (Lexical)' : 'RAG Embeddings (Semântico)' }}
              </span>
            </div>

            <div class="rag-metrics-row">
              <span class="rag-metric-pill" title="Registros recuperados / indexados">
                {{ res.retrieved_count }}/{{ res.total_indexed }} docs
              </span>
              <span class="rag-metric-pill" title="Tempo total de execução">
                {{ res.execution_time_ms }} ms
              </span>
              <span class="rag-metric-pill" title="Modelo LLM utilizado">
                LLM: {{ res.llm_model }}
              </span>
              <span v-if="res.embedding_model" class="rag-metric-pill" title="Modelo de Embeddings">
                Emb: {{ res.embedding_model }}
              </span>
            </div>
          </header>

          <!-- Resposta elaborada pela LLM -->
          <div class="rag-answer-box">
            <div class="rag-section-label">
              <span>Resposta Elaborada pela LLM</span>
            </div>
            <div class="rag-answer-text">{{ res.answer }}</div>
            <div v-if="res.used_fallback_answer" class="rag-fallback-note">
              Aviso: Resposta resumida localmente porque o serviço Gemini não respondeu no momento. Os registros recuperados abaixo continuam válidos.
            </div>
          </div>

          <!-- Documentos Recuperados -->
          <div class="rag-docs-box">
            <div class="rag-section-label">
              <span>Registros Recuperados do Banco ({{ res.documents.length }})</span>
              <span>{{ res.mode === 'simples' ? 'Score TF-IDF' : 'Similaridade Cosseno' }}</span>
            </div>

            <div
              v-for="doc in res.documents"
              :key="doc.doc_id"
              class="rag-doc-item"
            >
              <div class="rag-doc-top">
                <span class="rag-doc-title">{{ doc.title }}</span>
                <span class="rag-doc-score">
                  {{ res.mode === 'embeddings' ? `${(doc.score * 100).toFixed(1)}%` : doc.score.toFixed(4) }}
                </span>
              </div>
              <div class="rag-doc-content">{{ doc.content }}</div>
              <div v-if="doc.matched_terms.length > 0" class="rag-doc-terms">
                <span
                  v-for="term in doc.matched_terms"
                  :key="term"
                  class="rag-term-tag"
                >
                  {{ term }}
                </span>
              </div>
            </div>
          </div>
        </article>
      </section>

      <!-- Estado Inicial -->
      <section v-else-if="!isLoading" class="rag-empty-state">
        <h3>Agente Inteligente AgroContas pronto para consultar</h3>
        <p>
          Escolha entre <strong>RAG Simples</strong> (busca lexical por palavras-chave) ou
          <strong>RAG Embeddings</strong> (busca semântica vetorial), digite uma pergunta acima e clique em
          <strong>Consultar com RAG</strong>.
        </p>
      </section>
    </div>
  </div>
</template>
