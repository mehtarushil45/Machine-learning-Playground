import React, { useState, useRef, useCallback, useEffect } from 'react'
import { createPortal } from 'react-dom'
import { cn } from '../../utils/cn'

export interface TooltipProps {
  content: React.ReactNode
  children: React.ReactElement
  position?: 'top' | 'bottom' | 'left' | 'right'
  align?: 'left' | 'center' | 'right'
  className?: string
}

export function Tooltip({
  content,
  children,
  position = 'top',
  align = 'center',
  className = '',
}: TooltipProps) {
  const [isVisible, setIsVisible] = useState(false)
  const [coords, setCoords] = useState<{ top: number; left: number; transform: string }>({
    top: 0,
    left: 0,
    transform: 'translate(-50%, -100%)',
  })
  const triggerRef = useRef<HTMLDivElement>(null)

  const computePortalCoords = useCallback(() => {
    if (!triggerRef.current) return null
    const rect = triggerRef.current.getBoundingClientRect()
    const gap = 8

    if (position === 'bottom') {
      const left =
        align === 'left'
          ? rect.left
          : align === 'right'
            ? rect.right
            : rect.left + rect.width / 2
      const tx = align === 'left' ? '0%' : align === 'right' ? '-100%' : '-50%'
      return { top: rect.bottom + gap, left, transform: `translate(${tx}, 0%)` }
    }
    if (position === 'left') {
      return {
        top: rect.top + rect.height / 2,
        left: rect.left - gap,
        transform: 'translate(-100%, -50%)',
      }
    }
    if (position === 'right') {
      return {
        top: rect.top + rect.height / 2,
        left: rect.right + gap,
        transform: 'translate(0%, -50%)',
      }
    }

    // Default: top
    const left =
      align === 'left'
        ? rect.left
        : align === 'right'
          ? rect.right
          : rect.left + rect.width / 2
    const tx = align === 'left' ? '0%' : align === 'right' ? '-100%' : '-50%'
    return { top: rect.top - gap, left, transform: `translate(${tx}, -100%)` }
  }, [align, position])

  const showTooltip = () => {
    const next = computePortalCoords()
    if (next) setCoords(next)
    setIsVisible(true)
  }

  useEffect(() => {
    if (!isVisible) return
    const reposition = () => {
      const next = computePortalCoords()
      if (next) setCoords(next)
    }
    window.addEventListener('scroll', reposition, true)
    window.addEventListener('resize', reposition)
    return () => {
      window.removeEventListener('scroll', reposition, true)
      window.removeEventListener('resize', reposition)
    }
  }, [isVisible, computePortalCoords])

  return (
    <div
      ref={triggerRef}
      className="relative inline-flex"
      onMouseEnter={showTooltip}
      onMouseLeave={() => setIsVisible(false)}
      onFocus={showTooltip}
      onBlur={() => setIsVisible(false)}
    >
      {children}
      {isVisible &&
        typeof document !== 'undefined' &&
        createPortal(
          <div
            role="tooltip"
            className={cn(
              'fixed p-2.5 text-xs font-normal rounded-lg pointer-events-none transition-opacity duration-150',
              className,
            )}
            style={{
              top: coords.top,
              left: coords.left,
              transform: coords.transform,
              backgroundColor: 'var(--bb-overlay, #211C3C)',
              color: 'var(--bb-text, #F5F1EC)',
              border: '1px solid var(--bb-primary-border, rgba(107,92,166,0.28))',
              boxShadow: '0 12px 32px rgba(0, 0, 0, 0.45)',
              textTransform: 'none',
              letterSpacing: 'normal',
              whiteSpace: 'normal',
              width: 'max-content',
              maxWidth: '280px',
              zIndex: 99999,
            }}
          >
            {content}
          </div>,
          document.body,
        )}
    </div>
  )
}
