import type { Metadata } from 'next';
import './globals.css';
import './skins.css';
import { BackToTop } from '@/components/BackToTop';
import { Nav } from '@/components/Nav';
import { ThemeProvider } from '@/components/ThemeProvider';

export const metadata: Metadata = {
  title: '空投阿尔法 · 早期项目雷达',
  description: 'Web3 早期项目自动发现、多维评分与空投决策系统',
};

// 首帧前同步应用 3 套 UI 皮肤（aero / kinetic / prism），消除 FOUC 闪烁。
const themeInitScript = `(function(){try{var s=localStorage.getItem('aa-ui-skin');if(s!=='aero'&&s!=='kinetic'&&s!=='prism'){var lt=localStorage.getItem('aa-theme');if(lt==='dark'){s='kinetic';}else if(lt==='light'){s='aero';}else{s=window.matchMedia('(prefers-color-scheme: dark)').matches?'kinetic':'aero';}}document.documentElement.dataset.uiSkin=s;if(s==='kinetic'){document.documentElement.classList.add('dark');}else{document.documentElement.classList.remove('dark');}}catch(e){}})();`;

export default function RootLayout({ children }: { children: React.ReactNode }) {
  return (
    <html lang="zh-CN" data-ui-skin="aero" suppressHydrationWarning>
      <head>
        <script dangerouslySetInnerHTML={{ __html: themeInitScript }} />
      </head>
      <body className="min-h-screen">
        <ThemeProvider>
          <Nav />
          <div className="app-main">
            <main className="flex-1">{children}</main>
            <footer className="app-footer">
              <span>空投阿尔法 · Web3 空投 Alpha 识别与决策支持</span>
              <span>数据不构成投资建议 · score-v1.4</span>
            </footer>
          </div>
          <BackToTop />
        </ThemeProvider>
      </body>
    </html>
  );
}
