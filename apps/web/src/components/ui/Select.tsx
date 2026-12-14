import React, { useState, useRef, useEffect, useCallback, useId } from 'react'
import { createPortal } from 'react-dom'
import { ChevronDown, Check } from 'lucide-react'

export interface SelectOption {
  value: string
  label: string
  disabled?: boolean
}

export interface SelectGroup {
  label: string
  options: SelectOption[]
}

export interface SelectProps {
  value: string
  onChange: (value: string) => void
  options?: (SelectOption | SelectGroup)[]
  placeholder?: string
  disabled?: boolean
  className?: string
  id?: string
  name?: string
  style?: React.CSSProperties
}

const BB = {
  surface: 'var(--bb-surface, #1B1530)',
  elevated: 'var(--bb-elevated, #2A2247)',
  border: 'var(--bb-primary-border, rgba(107,92,166,0.22))',
  borderHover: 'rgba(107,92,166,0.40)',
  primary: 'var(--bb-primary, #4B3B7C)',
  primaryLight: 'var(--bb-primary-light, #6C5CA6)',
  text: 'var(--bb-text, #F5F1EC)',
  muted: 'var(--bb-muted, #9E93B8)',
  disabled: 'var(--bb-disabled, #3D3558)',
  gold: 'var(--bb-gold, #C9A24B)',
} as const

const MAX_DROPDOWN_HEIGHT = 196

export function Select({
  value,
  onChange,
  options = [],
  placeholder = 'Select an option...',
  disabled = false,
  className = '',
  id,
  name,
  style,
}: SelectProps) {
  const [isOpen, setIsOpen] = useState(false)
  const [highlightedIndex, setHighlightedIndex] = useState(-1)
  const listboxId = useId()
  const triggerRef = useRef<HTMLButtonElement>(null)
  const popoverRef = useRef<HTMLDivElement>(null)
  const [dropdownPosition, setDropdownPosition] = useState<{
    top: number
    left: number
    width: number
    maxHeight: number
  }>({
    top: 0,
    left: 0,
    width: 0,
    maxHeight: MAX_DROPDOWN_HEIGHT,
  })

  // Flatten options for label lookup and keyboard indexing
  const flatOptions: SelectOption[] = React.useMemo(() => {
    const list: SelectOption[] = []
    for (const item of options) {
      if ('options' in item) {
        list.push(...item.options)
      } else {
        list.push(item)
      }
    }
    return list
  }, [options])

  const flatIndexByValue = React.useMemo(() => {
    const map = new Map<string, number>()
    flatOptions.forEach((opt, i) => map.set(opt.value, i))
    return map
  }, [flatOptions])

  const selectedOption = flatOptions.find((o) => o.value === value)

  // Compute portal coordinates, flipping upward cleanly when near viewport bottom
  const computePosition = useCallback(() => {
    if (!triggerRef.current) return null
    const rect = triggerRef.current.getBoundingClientRect()
    const viewportHeight = typeof window !== 'undefined' ? window.innerHeight : 800
    const spaceBelow = viewportHeight - rect.bottom - 8
    const spaceAbove = rect.top - 8
    const openUpward = spaceBelow < 160 && spaceAbove > spaceBelow
    const maxHeight = Math.max(
      96,
      Math.min(MAX_DROPDOWN_HEIGHT, openUpward ? spaceAbove : spaceBelow),
    )
    const top = openUpward ? Math.max(8, rect.top - maxHeight - 6) : rect.bottom + 6

    return {
      top,
      left: rect.left,
      width: Math.max(rect.width, 200),
      maxHeight,
    }
  }, [])

  const updatePosition = useCallback(() => {
    const pos = computePosition()
    if (pos) {
      setDropdownPosition(pos)
    }
  }, [computePosition])

  const findNextEnabledIndex = useCallback(
    (startIndex: number, step: 1 | -1): number => {
      if (flatOptions.length === 0) return -1
      let idx = startIndex
      for (let i = 0; i < flatOptions.length; i += 1) {
        idx = (idx + step + flatOptions.length) % flatOptions.length
        if (!flatOptions[idx]?.disabled) {
          return idx
        }
      }
      return -1
    },
    [flatOptions],
  )

  const openDropdownWithInitialFocus = useCallback(() => {
    const pos = computePosition()
    if (pos) setDropdownPosition(pos)
    const selectedIdx = flatOptions.findIndex((o) => o.value === value && !o.disabled)
    const firstEnabled = selectedIdx >= 0 ? selectedIdx : findNextEnabledIndex(-1, 1)
    setHighlightedIndex(firstEnabled)
    setIsOpen(true)
  }, [computePosition, findNextEnabledIndex, flatOptions, value])

  const toggleDropdown = () => {
    if (disabled) return
    if (!isOpen) {
      openDropdownWithInitialFocus()
    } else {
      setIsOpen(false)
    }
  }

  // Reposition on scroll or resize
  useEffect(() => {
    if (!isOpen) return
    const handleScrollOrResize = () => {
      updatePosition()
    }
    window.addEventListener('scroll', handleScrollOrResize, true)
    window.addEventListener('resize', handleScrollOrResize)
    return () => {
      window.removeEventListener('scroll', handleScrollOrResize, true)
      window.removeEventListener('resize', handleScrollOrResize)
    }
  }, [isOpen, updatePosition])

  // Close on outside click
  useEffect(() => {
    if (!isOpen) return
    function handleClickOutside(event: MouseEvent) {
      const target = event.target as Node
      if (
        triggerRef.current &&
        !triggerRef.current.contains(target) &&
        popoverRef.current &&
        !popoverRef.current.contains(target)
      ) {
        setIsOpen(false)
      }
    }
    document.addEventListener('mousedown', handleClickOutside)
    return () => document.removeEventListener('mousedown', handleClickOutside)
  }, [isOpen])

  const handleSelect = (val: string, isDisabled?: boolean) => {
    if (isDisabled) return
    onChange(val)
    setIsOpen(false)
    triggerRef.current?.focus()
  }

  // Full ARIA listbox keyboard navigation
  const handleKeyDown = (e: React.KeyboardEvent) => {
    if (disabled) return
    if (e.key === 'ArrowDown') {
      e.preventDefault()
      if (!isOpen) {
        openDropdownWithInitialFocus()
      } else {
        setHighlightedIndex((prev) => findNextEnabledIndex(prev < 0 ? -1 : prev, 1))
      }
    } else if (e.key === 'ArrowUp') {
      e.preventDefault()
      if (!isOpen) {
        openDropdownWithInitialFocus()
      } else {
        setHighlightedIndex((prev) =>
          findNextEnabledIndex(prev < 0 ? flatOptions.length : prev, -1),
        )
      }
    } else if (e.key === 'Home' && isOpen) {
      e.preventDefault()
      setHighlightedIndex(findNextEnabledIndex(-1, 1))
    } else if (e.key === 'End' && isOpen) {
      e.preventDefault()
      setHighlightedIndex(findNextEnabledIndex(flatOptions.length, -1))
    } else if (e.key === 'Enter' || e.key === ' ') {
      e.preventDefault()
      if (!isOpen) {
        openDropdownWithInitialFocus()
      } else if (highlightedIndex >= 0 && flatOptions[highlightedIndex]) {
        const chosen = flatOptions[highlightedIndex]
        handleSelect(chosen.value, chosen.disabled)
      }
    } else if (e.key === 'Escape') {
      setIsOpen(false)
      triggerRef.current?.focus()
    }
  }

  const renderOption = (opt: SelectOption) => {
    const isSelected = opt.value === value
    const optionIndex = flatIndexByValue.get(opt.value) ?? -1
    const isHighlighted = optionIndex >= 0 && optionIndex === highlightedIndex

    return (
      <div
        key={opt.value}
        role="option"
        aria-selected={isSelected}
        aria-disabled={Boolean(opt.disabled)}
        onClick={() => handleSelect(opt.value, opt.disabled)}
        onMouseEnter={() => {
          if (!opt.disabled && optionIndex >= 0) {
            setHighlightedIndex(optionIndex)
          }
        }}
        className="flex items-center justify-between px-2.5 py-1.5 text-xs rounded-md cursor-pointer transition-colors"
        style={{
          background: isHighlighted
            ? 'rgba(107,92,166,0.24)'
            : isSelected
              ? 'rgba(107,92,166,0.18)'
              : 'transparent',
          color: opt.disabled ? BB.disabled : isSelected || isHighlighted ? BB.text : BB.muted,
          cursor: opt.disabled ? 'not-allowed' : 'pointer',
        }}
      >
        <span className="truncate">{opt.label}</span>
        {isSelected && (
          <Check className="w-3.5 h-3.5 shrink-0" style={{ color: BB.primaryLight }} />
        )}
      </div>
    )
  }

  return (
    <div className={`relative inline-block w-full ${className}`} style={style}>
      <button
        ref={triggerRef}
        id={id}
        name={name}
        type="button"
        disabled={disabled}
        aria-haspopup="listbox"
        aria-expanded={isOpen}
        aria-controls={isOpen ? listboxId : undefined}
        onClick={toggleDropdown}
        onKeyDown={handleKeyDown}
        className="w-full flex items-center justify-between gap-2 px-3 py-2 text-xs font-medium rounded-lg select-none cursor-pointer focus:outline-none"
        style={{
          background: BB.elevated,
          border: `1px solid ${isOpen ? BB.primaryLight : BB.border}`,
          color: selectedOption ? BB.text : BB.muted,
          fontFamily: 'var(--font-ui)',
          opacity: disabled ? 0.5 : 1,
          cursor: disabled ? 'not-allowed' : 'pointer',
          transition: 'border-color 120ms ease',
        }}
      >
        <span className="truncate text-left flex-1">
          {selectedOption ? selectedOption.label : placeholder}
        </span>
        <ChevronDown
          className={`w-3.5 h-3.5 shrink-0 transition-transform duration-150 ${
            isOpen ? 'rotate-180' : ''
          }`}
          style={{ color: BB.muted }}
        />
      </button>

      {isOpen &&
        createPortal(
          <div
            ref={popoverRef}
            id={listboxId}
            role="listbox"
            style={{
              position: 'fixed',
              top: dropdownPosition.top,
              left: dropdownPosition.left,
              width: dropdownPosition.width,
              maxHeight: dropdownPosition.maxHeight,
              overflowY: 'auto',
              zIndex: 99999, // Render via body portal above all cards and modals
              background: BB.surface,
              border: `1px solid ${BB.borderHover}`,
              borderRadius: '8px',
              boxShadow: '0 12px 32px rgba(0,0,0,0.45)',
              backdropFilter: 'blur(16px)',
              padding: '4px',
              fontFamily: 'var(--font-ui)',
            }}
          >
            {flatOptions.length === 0 ? (
              <div className="px-3 py-2 text-xs text-center" style={{ color: BB.muted }}>
                No options available
              </div>
            ) : (
              options.map((item, idx) => {
                if ('options' in item) {
                  return (
                    <div key={item.label || idx} className="py-1">
                      <div
                        className="px-2.5 py-1 text-[10px] font-bold uppercase tracking-wider"
                        style={{ color: BB.gold }}
                      >
                        {item.label}
                      </div>
                      {item.options.map((opt) => renderOption(opt))}
                    </div>
                  )
                }
                return renderOption(item)
              })
            )}
          </div>,
          document.body,
        )}
    </div>
  )
}
