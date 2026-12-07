import { useEffect, useState } from 'react';

import ApiKeySettings from './components/ApiKeySettings';
import Home from './pages/Home';
import History from './pages/History';

type Page = 'home' | 'history';

function readPage(): Page {
  return window.location.hash === '#/history' ? 'history' : 'home';
}

export default function App() {
  const [page, setPage] = useState<Page>(readPage);
  // 密钥变更后用计数器强制页面重挂载，让请求带上新密钥
  const [keyVersion, setKeyVersion] = useState(0);

  useEffect(() => {
    const onHashChange = () => setPage(readPage());
    window.addEventListener('hashchange', onHashChange);
    return () => window.removeEventListener('hashchange', onHashChange);
  }, []);

  const navigate = (next: Page) => {
    window.location.hash = next === 'history' ? '#/history' : '#/';
    setPage(next);
  };

  return (
    <div className="app-shell">
      <header className="app-header">
        <h1 className="app-title">AIGC_FREE</h1>
        <nav className="app-nav" aria-label="主导航">
          <button
            type="button"
            className={page === 'home' ? 'nav-link is-active' : 'nav-link'}
            aria-current={page === 'home' ? 'page' : undefined}
            onClick={() => navigate('home')}
          >
            生成
          </button>
          <button
            type="button"
            className={page === 'history' ? 'nav-link is-active' : 'nav-link'}
            aria-current={page === 'history' ? 'page' : undefined}
            onClick={() => navigate('history')}
          >
            历史
          </button>
        </nav>
        <ApiKeySettings onChange={() => setKeyVersion((prev) => prev + 1)} />
      </header>

      <main className="app-main" key={keyVersion}>
        {page === 'home' ? <Home /> : <History />}
      </main>

      <footer className="app-footer">输入主题，自动完成分镜、生图、生视频、配音与合成。</footer>
    </div>
  );
}
