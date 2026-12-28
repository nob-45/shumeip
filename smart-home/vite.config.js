import { defineConfig, loadEnv } from 'vite'
import vue from '@vitejs/plugin-vue'
import tailwindcss from '@tailwindcss/vite'

export default defineConfig(({ mode }) => {
  const env = loadEnv(mode, process.cwd(), '')
  return {
    plugins: [vue(), tailwindcss()],
    // 使用相对路径，部署到任意静态托管（Netlify / OSS / GitHub Pages 子路径）都能直接打开
    base: './',
    server: {
      host: '127.0.0.1',
      port: 5173,
      open: false,
      // 开发时把 WebSocket 转发到树莓派上的 Python 服务：python3 -m server --port 8000
      proxy: {
        '/ws': {
          target: process.env.WS_PROXY || env.WS_PROXY || 'ws://127.0.0.1:8000',
          ws: true,
          changeOrigin: true
        }
      },
      watch: {
        // 编辑器/工具写文件时产生的临时目录（例如 .gitignore.<pid>.tmpdir）会触发 EBUSY
        ignored: ['**/*.tmpdir/**', '**/tmpdir/**']
      }
    }
  }
})
