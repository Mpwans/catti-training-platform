import type { Metadata } from "next";
import "./globals.css";

export const metadata: Metadata = {
  title: "译研台｜CATTI 日语二笔训练",
  description: "本地优先的日语 CATTI 二笔翻译训练与复盘工作台。",
  icons: {
    icon: "/favicon.svg",
    shortcut: "/favicon.svg",
  },
};

export default function RootLayout({
  children,
}: Readonly<{
  children: React.ReactNode;
}>) {
  return (
    <html lang="zh-CN">
      <body>{children}</body>
    </html>
  );
}
