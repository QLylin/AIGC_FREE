import { useEffect, useState } from 'react';

import { getApiKey, setApiKey } from '../api/client';

interface ApiKeySettingsProps {
  /** 密钥变更后通知父组件重新拉取数据 */
  onChange?: () => void;
}

/**
 * 运行时配置 API Key。
 *
 * 后端启用鉴权后，前端必须带 X-API-Key。这里把密钥存在 localStorage，
 * 部署后无需重新构建就能改。密钥留空时后端按匿名处理（仅未配置 API_KEYS 时可用）。
 */
export default function ApiKeySettings({ onChange }: ApiKeySettingsProps) {
  const [open, setOpen] = useState(false);
  const [value, setValue] = useState('');
  const [saved, setSaved] = useState(false);

  useEffect(() => {
    setValue(getApiKey());
  }, []);

  const save = () => {
    setApiKey(value.trim());
    setSaved(true);
    onChange?.();
    window.setTimeout(() => setSaved(false), 2000);
  };

  const clear = () => {
    setValue('');
    setApiKey('');
    onChange?.();
  };

  const configured = Boolean(getApiKey());

  return (
    <div className="api-key-settings">
      <button
        type="button"
        className="api-key-toggle"
        aria-expanded={open}
        onClick={() => setOpen((prev) => !prev)}
      >
        访问密钥{configured ? '（已配置）' : '（未配置）'}
      </button>

      {open && (
        <div className="api-key-panel">
          <label htmlFor="api-key-input">API Key</label>
          <input
            id="api-key-input"
            type="password"
            value={value}
            autoComplete="off"
            placeholder="留空表示后端未启用鉴权"
            onChange={(event) => setValue(event.target.value)}
          />
          <div className="api-key-actions">
            <button type="button" onClick={save}>
              保存
            </button>
            <button type="button" onClick={clear}>
              清除
            </button>
            {saved && <span role="status">已保存</span>}
          </div>
          <p className="api-key-hint">
            密钥只存在本机浏览器，请求时通过 X-API-Key 头发送。
          </p>
        </div>
      )}
    </div>
  );
}
