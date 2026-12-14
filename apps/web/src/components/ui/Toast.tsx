import React from 'react'
import { X } from 'lucide-react'
import { cn } from '../../utils/cn'
import { TOAST_VARIANT_CONFIGS, type ToastVariant } from './toastConfig'

export interface ToastProps extends React.HTMLAttributes<HTMLDivElement> {
  variant?: ToastVariant
  title?: string
  description?: string
  onClose?: () => void
}

export function Toast({
  className,
  variant = 'info',
  title,
  description,
  onClose,
  children,
  ...props
}: ToastProps) {
  const config = TOAST_VARIANT_CONFIGS[variant] || TOAST_VARIANT_CONFIGS.info
  const IconComponent = config.icon

  return (
    <div
      role="alert"
      data-variant={variant}
      className={cn(
        // Base: rounded asymmetric corners, 3px left colored border
        'pointer-events-auto flex items-start gap-3 p-4 text-[#F5F1EC] shadow-2xl backdrop-blur-xl transition-all duration-200 animate-in slide-in-from-bottom-5',
        'rounded-tl-xl rounded-tr-xl rounded-bl-xl rounded-br-none',
        'border border-l-[3px]',
        config.borderColor,
        config.bgColor,
        config.accentBorder,
        className,
      )}
      {...props}
    >
      <div className={cn('mt-0.5 shrink-0', config.iconColor)}>
        <IconComponent className="w-5 h-5" />
      </div>

      <div className="flex-1 min-w-0 space-y-0.5">
        {title && (
          <h5
            className="text-xs font-bold text-[#F5F1EC]"
            style={{ fontFamily: 'var(--font-ui)' }}
          >
            {title}
          </h5>
        )}
        {description && (
          <p className="text-[11px] text-[#9E93B8] leading-relaxed">{description}</p>
        )}
        {children}
      </div>

      {onClose && (
        <button
          type="button"
          onClick={onClose}
          className="text-[#5E5480] hover:text-[#F5F1EC] transition-colors p-0.5 cursor-pointer"
          aria-label="Close notification"
        >
          <X className="w-4 h-4" />
        </button>
      )}
    </div>
  )
}
