import {
  CheckCircle2,
  AlertOctagon,
  Info,
  AlertTriangle,
  type LucideIcon,
} from 'lucide-react';

export type ToastVariant = 'success' | 'error' | 'info' | 'warning';

export interface ToastVariantConfig {
  icon: LucideIcon;
  iconColor: string;
  borderColor: string;
  bgColor: string;
  accentBorder: string;
}

/**
 * Blueberry & Maroon Toast Notifications.
 * Each variant has a colored 3px left border as the visual accent — no neon glows.
 */
export const TOAST_VARIANT_CONFIGS: Record<ToastVariant, ToastVariantConfig> = {
  success: {
    icon: CheckCircle2,
    iconColor: 'text-[#C9A24B]',
    borderColor: 'border-[rgba(107,92,166,0.25)]',
    bgColor: 'bg-[#1B1530]/95',
    accentBorder: 'border-l-[#C9A24B]',
  },
  error: {
    icon: AlertOctagon,
    iconColor: 'text-[#B23A4E]',
    borderColor: 'border-[rgba(110,20,35,0.35)]',
    bgColor: 'bg-[#1B1530]/95',
    accentBorder: 'border-l-[#6E1423]',
  },
  info: {
    icon: Info,
    iconColor: 'text-[#6C5CA6]',
    borderColor: 'border-[rgba(107,92,166,0.25)]',
    bgColor: 'bg-[#1B1530]/95',
    accentBorder: 'border-l-[#4B3B7C]',
  },
  warning: {
    icon: AlertTriangle,
    iconColor: 'text-amber-400',
    borderColor: 'border-[rgba(107,92,166,0.20)]',
    bgColor: 'bg-[#1B1530]/95',
    accentBorder: 'border-l-amber-500',
  },
};
