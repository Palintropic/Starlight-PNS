// A page whose code is downloaded the first time it is opened.
//
// The download can fail: the network dropped, or a new version was deployed while this tab stayed
// open and the old file is gone. Without a boundary that error would take the whole dashboard down,
// so it is caught here and the rest keeps working. The browser remembers a failed import, so the
// way out is to reload the page, not to try the import again.
import { Component, Suspense, type ReactNode } from 'react';

export default class LazyPage extends Component<{ children: ReactNode }, { failed: boolean }> {
  state = { failed: false };

  static getDerivedStateFromError() {
    return { failed: true };
  }

  render() {
    if (this.state.failed) {
      return (
        <div className="state-msg error" role="alert">
          这一页没能打开，可能是面板刚更新过，或者网络断了一下。
          <button className="btn btn-accent" onClick={() => window.location.reload()}>刷新页面</button>
        </div>
      );
    }
    return <Suspense fallback={<div className="state-msg">加载中…</div>}>{this.props.children}</Suspense>;
  }
}
