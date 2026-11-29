/** @type {import('next').NextConfig} */
const nextConfig = {
  reactStrictMode: true,
  distDir: process.env.NEXT_DIST_DIR || ".next",
  // 生成最小化的独立运行产物，供多阶段 Dockerfile 使用。
  output: "standalone",
};

export default nextConfig;
