"use client";

import ReactMarkdown from "react-markdown";
import remarkGfm from "remark-gfm";
import { apiUrl } from "@/lib/api";

// Agent answers link to backend paths like /api/reports/<id>/docx. In development the
// API runs on another origin, so those links are rewritten to point at it.
export default function Markdown({ children }: { children: string }) {
  return (
    <ReactMarkdown
      remarkPlugins={[remarkGfm]}
      disallowedElements={["img"]} // answers never need images, and a remote one would leak that it was viewed
      components={{
        a: ({ href, children: text }) => {
          const target = href?.startsWith("/api/") ? apiUrl(href) : href;
          const external = target?.startsWith("http");
          return (
            <a href={target} target={external ? "_blank" : undefined} rel={external ? "noreferrer noopener" : undefined}>
              {text}
            </a>
          );
        },
      }}
    >
      {children}
    </ReactMarkdown>
  );
}
