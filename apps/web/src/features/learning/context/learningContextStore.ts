import { createContext, useContext } from 'react';
import type { HeadsUpCard, PitfallStory } from '../rules/types';

export interface LearningContextValue {
  learningMode: boolean;
  toggleLearningMode: () => void;
  learningAidsAllowed: boolean;
  setLearningAidsAllowed: (allowed: boolean) => void;
  activeCards: HeadsUpCard[];
  dismissCard: (ruleId: string) => void;
  resetDismissedCards: () => void;
  stories: PitfallStory[];
  loadStoryDataset: (storyId: string) => Promise<unknown>;
  logSignal: (eventType: string, cardId?: string, lessonId?: string, page?: string) => void;
}

const NOOP = () => {};
const NOOP_ASYNC = async () => null;

const DEFAULT_LEARNING_CONTEXT: LearningContextValue = {
  learningMode: true,
  toggleLearningMode: NOOP,
  learningAidsAllowed: true,
  setLearningAidsAllowed: NOOP,
  activeCards: [],
  dismissCard: NOOP,
  resetDismissedCards: NOOP,
  stories: [],
  loadStoryDataset: NOOP_ASYNC,
  logSignal: NOOP,
};

export const LearningContext = createContext<LearningContextValue | null>(null);

export function useLearning(): LearningContextValue {
  const context = useContext(LearningContext);
  return context ?? DEFAULT_LEARNING_CONTEXT;
}
