/**
 * Learning Context & State Provider.
 *
 * Coordinates:
 * - Global Learning Mode toggle (persisted, default true for students)
 * - Server-side / Exam learning aids gatekeeper (B10)
 * - Dismissible Heads-Up Cards evaluation per project
 * - Guided lesson progress and checks
 * - Private pilot signal telemetry
 */

import React, { useEffect, useState, useMemo, useCallback } from 'react'
import { PitfallStory, LearningProjectState } from '../rules/types'
import { evaluateHeadsUpRules } from '../rules/registry'
import { apiClient, getInMemoryAccessToken } from '../../../services/apiClient'
import { LearningContext, type LearningContextValue } from './learningContextStore'

function learningHeaders(includeJson = false): Record<string, string> {
  const headers: Record<string, string> = { 'X-ML-Auth': '1' }
  if (includeJson) {
    headers['Content-Type'] = 'application/json'
  }
  const token = getInMemoryAccessToken()
  if (token) {
    headers['Authorization'] = `Bearer ${token}`
  }
  return headers
}

export function LearningProvider({
  children,
  projectState,
  initialLearningAidsAllowed = true,
}: {
  children: React.ReactNode
  projectState?: LearningProjectState
  initialLearningAidsAllowed?: boolean
}) {
  // Global Learning Mode toggle (default true for student learning)
  const [learningMode, setLearningMode] = useState<boolean>(() => {
    try {
      const stored = localStorage.getItem('apex_learning_mode_enabled')
      return stored !== null ? JSON.parse(stored) : true
    } catch {
      return true
    }
  })

  // Learning aids enabled by instructor (default true, false on strict exams)
  const [learningAidsAllowed, setLearningAidsAllowed] = useState<boolean>(initialLearningAidsAllowed)

  // Dismissed cards per project
  const dismissedStorageKey = projectState?.dataset?.datasetId
    ? `apex_dismissed_cards_${projectState.dataset.datasetId}`
    : 'apex_dismissed_cards'

  const [dismissedCardIds, setDismissedCardIds] = useState<Set<string>>(() => {
    try {
      const stored = localStorage.getItem(dismissedStorageKey)
      return stored ? new Set(JSON.parse(stored)) : new Set()
    } catch {
      return new Set()
    }
  })

  useEffect(() => {
    const timer = Promise.resolve().then(() => {
      try {
        const stored = localStorage.getItem(dismissedStorageKey)
        setDismissedCardIds(stored ? new Set(JSON.parse(stored)) : new Set())
      } catch {
        setDismissedCardIds(new Set())
      }
    })
    return () => {
      void timer
    }
  }, [dismissedStorageKey])

  const [stories, setStories] = useState<PitfallStory[]>([])

  // Telemetry logger (Part F)
  const logSignal = useCallback((eventType: string, cardId?: string, lessonId?: string, page?: string) => {
    try {
      fetch(apiClient.getUrl('/learning/signals'), {
        method: 'POST',
        credentials: 'include',
        headers: learningHeaders(true),
        body: JSON.stringify({
          event_type: eventType,
          card_id: cardId,
          lesson_id: lessonId,
          context_page: page || window.location.pathname,
          learning_mode_enabled: learningMode,
        }),
      }).catch(() => {})
    } catch {
      // Telemetry fail-open
    }
  }, [learningMode])

  // Fetch pitfall stories
  useEffect(() => {
    fetch(apiClient.getUrl('/learning/stories'), {
      credentials: 'include',
      headers: learningHeaders(false),
    })
      .then((res) => (res.ok ? res.json() : []))
      .then((data) => {
        if (Array.isArray(data)) {
          setStories(data)
        }
      })
      .catch(() => {})
  }, [])

  const toggleLearningMode = useCallback(() => {
    setLearningMode((prev) => {
      const next = !prev
      try {
        localStorage.setItem('apex_learning_mode_enabled', JSON.stringify(next))
      } catch {
        // ignore storage quota errors
      }
      logSignal('learning_mode_toggled', undefined, undefined, window.location.pathname)
      return next
    })
  }, [logSignal])

  const dismissCard = useCallback((ruleId: string) => {
    setDismissedCardIds((prev) => {
      const next = new Set(prev)
      next.add(ruleId)
      try {
        localStorage.setItem(dismissedStorageKey, JSON.stringify(Array.from(next)))
      } catch {
        // ignore storage quota errors
      }
      logSignal('card_dismissed', ruleId, undefined, window.location.pathname)
      return next
    })
  }, [logSignal, dismissedStorageKey])

  const resetDismissedCards = useCallback(() => {
    setDismissedCardIds(new Set())
    try {
      localStorage.removeItem(dismissedStorageKey)
    } catch {
      // ignore storage quota errors
    }
  }, [dismissedStorageKey])

  // Evaluate active Heads-Up cards from real project state
  const activeCards = useMemo(() => {
    if (!learningAidsAllowed) return [] // Disabled by instructor on exam
    if (!projectState) return []
    return evaluateHeadsUpRules(projectState, dismissedCardIds)
  }, [projectState, dismissedCardIds, learningAidsAllowed])



  const loadStoryDataset = useCallback(
    async (storyId: string) => {
      try {
        const res = await fetch(apiClient.getUrl(`/learning/stories/${encodeURIComponent(storyId)}/load`), {
          method: 'POST',
          credentials: 'include',
          headers: learningHeaders(false),
        })
        if (!res.ok) throw new Error('Failed to load story dataset')
        return await res.json()
      } catch (err: unknown) {
        console.warn('Error loading story dataset:', err)
        return null
      }
    },
    [],
  )

  const value: LearningContextValue = {
    learningMode,
    toggleLearningMode,
    learningAidsAllowed,
    setLearningAidsAllowed,
    activeCards,
    dismissCard,
    resetDismissedCards,
    stories,
    loadStoryDataset,
    logSignal,
  }

  return <LearningContext.Provider value={value}>{children}</LearningContext.Provider>
}
