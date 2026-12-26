# Three.js / WebGL 核心规范

- **渲染循环零分配**：`animate()` / `tick()` / `requestAnimationFrame` 回调内禁止 `new THREE.Vector3/Matrix4/Quaternion/Euler/Color/Raycaster` 与 `getObjectByName()` / `.traverse()`，应提升为模块级或实例级复用临时对象。
- **严禁帧内创建 GPU 对象**：禁止在渲染循环中 `new *Geometry / *Material / *Texture / Mesh / WebGLRenderTarget`。
- **显式 GPU 资源释放**：创建 `Geometry`、`Material`、`Texture`、`WebGLRenderTarget` 后必须在销毁路径调用 `.dispose()`，防止 WebGL 上下文显存泄漏与 Context Lost。
- **Shader 与资产边界**：禁止手改二进制 `.glb` / `.fbx` / `.ktx2` / `.wasm`；GLSL/WGSL 修改后须核对编译日志与 uniform 命名一致。
- **DPR 与 Resize 收敛**：监听 `resize` 更新相机与 renderer 尺寸，合理限制 `setPixelRatio(Math.min(devicePixelRatio, 2))`，并在卸载时移除监听与 `cancelAnimationFrame`。
