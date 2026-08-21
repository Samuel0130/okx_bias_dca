import type { Metadata } from "next";
import "./globals.css";

export const metadata: Metadata = {
  title: "OKX 涨幅榜·波差DCA 模拟盘",
};

export default function RootLayout({ children }: { children: React.ReactNode }) {
  return (
    <html lang="zh-CN">
      <body>{children}</body>
    </html>
  );
}
