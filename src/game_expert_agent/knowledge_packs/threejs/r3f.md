# React Three Fiber (R3F) 规范

- **禁在 `useFrame` 内 `setState`**：每帧动画直接修改 `meshRef.current` / `materialRef.current` 属性，禁止触发 React 组件重渲染。
- **复用临时数学对象**：`useFrame` 回调内不得 `new THREE.Vector3()` 等对象，使用 `useMemo` 或模块级 scratch 变量复用。
- **资源缓存与卸载**：加载 GLTF/Texture 优先复用 `useLoader` / `drei` 钩子；手动创建的 Geometry/Material 在 `useEffect` cleanup 中 `.dispose()`。
- **避免 JSX 内联对象抖动**：避免在高频渲染组件中传入每次新建的数组/几何体实例，必要时用 `useMemo` 固定引用。
