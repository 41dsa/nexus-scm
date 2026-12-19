import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import App from "../App";

describe("应用骨架", () => {
  it("未登录时展示企业登录入口与本地模拟账号", () => {
    render(<App />);
    expect(screen.getByRole("heading", { level: 1 })).toHaveTextContent("企业供应链智能监控");
    expect(screen.getByRole("group", { name: "本地模拟账号" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "以供应链总监身份登录" })).toBeInTheDocument();
  });
});
