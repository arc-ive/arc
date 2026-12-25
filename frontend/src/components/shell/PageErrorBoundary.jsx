import { Component } from 'react'
import { ErrorState } from '../ui/ErrorState.jsx'

/** Keeps the navigation usable when one page crashes. React has no hook for this. */
export class PageErrorBoundary extends Component {
  state = { failed: false }

  static getDerivedStateFromError() {
    return { failed: true }
  }

  render() {
    if (!this.state.failed) return this.props.children
    return (
      <ErrorState
        title="This page could not be shown"
        message="The rest of Arc still works. Try again, or open another page."
        onRetry={() => this.setState({ failed: false })}
      />
    )
  }
}
