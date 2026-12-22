// WebGL 2 plumbing: programs, and textures that hold tables of numbers.
const HEAD = `#version 300 es
precision highp float;
precision highp int;
precision highp sampler2D;
`;

export function context(canvas) {
  const gl = canvas.getContext("webgl2", {antialias: true, alpha: false});
  if (!gl) return null;

  function program(vertex, fragment) {
    const p = gl.createProgram();
    for (const [type, source] of [[gl.VERTEX_SHADER, vertex], [gl.FRAGMENT_SHADER, fragment]]) {
      const s = gl.createShader(type);
      gl.shaderSource(s, HEAD + source);
      gl.compileShader(s);
      if (!gl.getShaderParameter(s, gl.COMPILE_STATUS)) throw new Error(gl.getShaderInfoLog(s));
      gl.attachShader(p, s);
    }
    gl.linkProgram(p);
    if (!gl.getProgramParameter(p, gl.LINK_STATUS)) throw new Error(gl.getProgramInfoLog(p));
    const places = {};
    const setters = {2: "uniform2fv", 3: "uniform3fv"};
    return (values) => {  // a number, a vector, a matrix, or {table}, bound in the order given
      gl.useProgram(p);
      let unit = 0;
      for (const [name, v] of Object.entries(values)) {
        const at = (places[name] ??= gl.getUniformLocation(p, name));
        if (at === null) continue;
        if (typeof v === "number") gl.uniform1f(at, v);
        else if (v.table) {
          gl.activeTexture(gl.TEXTURE0 + unit);
          gl.bindTexture(gl.TEXTURE_2D, v.table);
          gl.uniform1i(at, unit++);
        } else if (v.length === 16) gl.uniformMatrix4fv(at, false, v);
        else gl[setters[v.length]](at, v);
      }
    };
  }

  function table(width, height, data, into = gl.createTexture()) {
    gl.activeTexture(gl.TEXTURE0);
    gl.bindTexture(gl.TEXTURE_2D, into);
    gl.texImage2D(gl.TEXTURE_2D, 0, gl.RGBA32F, width, height, 0, gl.RGBA, gl.FLOAT, data);
    gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MIN_FILTER, gl.NEAREST);
    gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MAG_FILTER, gl.NEAREST);
    return into;
  }

  return {gl, program, table};
}
