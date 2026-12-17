import { Component } from 'react'
import type { ErrorInfo, ReactNode } from 'react'

interface ErrorBoundaryProps {
  children: ReactNode
}

interface ErrorBoundaryState {
  hasError: boolean
  message: string
}

export default class ErrorBoundary extends Component<ErrorBoundaryProps, ErrorBoundaryState> {
  state: ErrorBoundaryState = { hasError: false, message: '' }

  static getDerivedStateFromError(error: unknown): ErrorBoundaryState {
    const message = error instanceof Error ? error.message : '页面渲染发生未知错误'
    return { hasError: true, message }
  }

  componentDidCatch(error: Error, info: ErrorInfo) {
    console.error('页面渲染异常：', error, info.componentStack)
  }

  render() {
    if (!this.state.hasError) return this.props.children
    return (
      <div className="grid min-h-screen place-items-center bg-mist p-6 text-ink">
        <div className="w-full max-w-[460px] rounded-card border border-line bg-panel p-6 shadow">
          <h1 className="text-base font-bold">页面出了点问题</h1>
          <p className="mt-2 text-sm text-ink-soft">
            前端渲染发生异常，你的数据不会因此丢失。可以刷新页面重试。
          </p>
          <p className="mt-2 break-all rounded-lg bg-brand-soft px-3 py-2 text-xs text-ink-soft">
            {this.state.message || '未知错误'}
          </p>
          <button
            type="button"
            onClick={() => window.location.reload()}
            className="mt-4 rounded-[10px] bg-brand px-4 py-2 text-sm font-semibold text-white transition-colors hover:bg-brand-deep"
          >
            刷新页面
          </button>
        </div>
      </div>
    )
  }
}
