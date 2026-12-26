use std::{f32::consts::TAU, time::Duration};

#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub(crate) struct Rect {
    pub left: i32,
    pub top: i32,
    pub right: i32,
    pub bottom: i32,
}

impl Rect {
    fn around(x: f32, y: f32, rx: f32, ry: f32) -> Self {
        Self {
            left: (x - rx).floor() as i32,
            top: (y - ry).floor() as i32,
            right: (x + rx).ceil() as i32,
            bottom: (y + ry).ceil() as i32,
        }
    }

    pub fn empty(self) -> bool {
        self.left >= self.right || self.top >= self.bottom
    }

    fn clipped(self, w: i32, h: i32) -> Self {
        Self {
            left: self.left.clamp(0, w),
            top: self.top.clamp(0, h),
            right: self.right.clamp(0, w),
            bottom: self.bottom.clamp(0, h),
        }
    }
}

#[derive(Clone, Copy, Default)]
struct Point {
    x: f32,
    y: f32,
}

struct Random(u64);

impl Random {
    fn next(&mut self) -> u64 {
        self.0 = self.0.wrapping_add(0x9e3779b97f4a7c15);
        let mut value = self.0;
        value = (value ^ (value >> 30)).wrapping_mul(0xbf58476d1ce4e5b9);
        value = (value ^ (value >> 27)).wrapping_mul(0x94d049bb133111eb);
        value ^ (value >> 31)
    }

    fn unit(&mut self) -> f32 {
        (self.next() >> 40) as f32 / 16_777_216.0
    }

    fn between(&mut self, a: f32, b: f32) -> f32 {
        a + (b - a) * self.unit()
    }
}

fn smooth(t: f32) -> f32 {
    let t = t.clamp(0.0, 1.0);
    t * t * (3.0 - 2.0 * t)
}

fn layers(t: f32) -> f32 {
    let t = (1.0 - t).max(0.0);
    t * t
}

fn rgb(r: f32, g: f32, b: f32) -> u32 {
    ((r.clamp(0.0, 255.0) as u32) << 16)
        | ((g.clamp(0.0, 255.0) as u32) << 8)
        | b.clamp(0.0, 255.0) as u32
}

fn blend(dst: &mut u32, src: u32, alpha: f32) {
    let a = (alpha.clamp(0.0, 1.0) * 256.0) as u32;
    let b = 256 - a;
    let rb = ((*dst & 0xff00ff) * b + (src & 0xff00ff) * a) & 0xff00ff00;
    let g = ((*dst & 0x00ff00) * b + (src & 0x00ff00) * a) & 0x00ff0000;
    *dst = (rb | g) >> 8;
}

#[derive(Clone, Copy)]
struct Scene {
    w: i32,
    h: i32,
    calm: [Rect; 4],
    quiet_right: f32,
    fade: f32,
    horizon: f32,
    sun: Point,
    orbit: Point,
    angle: f32,
}

impl Scene {
    fn visibility(self, x: f32, y: f32) -> f32 {
        if x >= self.quiet_right {
            return 1.0;
        }
        let mut distance = self.fade * self.fade;
        for rect in self.calm {
            if !rect.empty() {
                let dx = (rect.left as f32 - x).max(x - rect.right as f32).max(0.0);
                let dy = (rect.top as f32 - y).max(y - rect.bottom as f32).max(0.0);
                distance = distance.min(dx * dx + dy * dy);
            }
        }
        // Round the corners of the fade so it follows the text softly.
        smooth(distance.sqrt() / self.fade)
    }

    fn reflected(self, p: Point) -> Point {
        Point {
            x: p.x + ((self.horizon - p.y) * 0.035).sin() * self.fade * 0.045,
            y: self.horizon + (self.horizon - p.y) * 0.48,
        }
    }

    fn water(self, y: f32) -> f32 {
        let depth = (y - self.horizon) / (self.h as f32 * 0.35);
        if depth < 0.0 {
            return 0.0;
        }
        (0.35 + 0.064 * (y * 0.50).sin()) * layers(depth)
    }

    fn orbit_at(self, distance: f32, phase: f32) -> Point {
        let (sin, cos) = phase.sin_cos();
        let x = self.orbit.x * distance * cos;
        let y = self.orbit.y * distance * sin;
        let (s, c) = self.angle.sin_cos();
        Point {
            x: self.sun.x + c * x - s * y,
            y: self.sun.y + s * x + c * y,
        }
    }
}

struct Canvas<'a> {
    scene: Scene,
    pixels: &'a mut [u32],
}

impl Canvas<'_> {
    fn shade(&mut self, x: i32, y: i32, color: u32, alpha: f32) {
        let alpha = alpha * self.scene.visibility(x as f32, y as f32);
        if alpha > 0.004 {
            blend(
                &mut self.pixels[(y * self.scene.w + x) as usize],
                color,
                alpha,
            );
        }
    }

    fn dot(&mut self, star: Star, pulse: f32) {
        let Star {
            p,
            radius,
            color,
            light,
            ..
        } = star;
        let rect = Rect::around(p.x, p.y, radius, radius).clipped(self.scene.w, self.scene.h);
        for y in rect.top..rect.bottom {
            for x in rect.left..rect.right {
                let dx = (x as f32 + 0.5 - p.x) / radius;
                let dy = (y as f32 + 0.5 - p.y) / radius;
                self.shade(x, y, color, layers(dx * dx + dy * dy) * light * pulse);
            }
        }
    }
}

#[derive(Clone, Copy, Default)]
struct Star {
    p: Point,
    radius: f32,
    color: u32,
    light: f32,
    phase: f32,
}

const TWINKLES: usize = 21;
const ORBITS: [f32; 8] = [0.192, 0.285, 0.36, 0.46, 0.61, 0.76, 0.9, 1.0];

// Orbital distances are compressed so the inner planets can be seen.
const PHASES: [f32; 8] = [2.85, 0.3, 4.15, 1.0, 3.05, 5.85, 2.05, 4.35];
const RADII: [f32; 9] = [22.0, 3.1, 5.2, 6.2, 4.2, 15.5, 12.2, 8.4, 7.9];

struct Sprite {
    pixels: Vec<u32>,
    half: i32,
}

impl Sprite {
    fn new(body: usize, scale: f32) -> Option<Self> {
        let r = (RADII[body] * scale).max(2.5);
        let half = (r * if body == 6 {
            2.2
        } else if body == 0 {
            2.8
        } else {
            1.26
        })
        .ceil() as i32;
        let size = (half * 2 + 1) as usize;
        let mut pixels = Vec::new();
        pixels.try_reserve_exact(size * size).ok()?;
        for y in -half..=half {
            for x in -half..=half {
                pixels.push(body_pixel(body, x as f32 / r, y as f32 / r, r));
            }
        }
        Some(Self { pixels, half })
    }

    fn rect(&self, p: Point, mirror: bool) -> Rect {
        let half = self.half as f32 + 1.0;
        Rect::around(p.x, p.y, half, half * if mirror { 0.52 } else { 1.0 })
    }

    fn draw(&self, canvas: &mut Canvas<'_>, p: Point, direction: Point, mirror: bool) {
        let rect = self.rect(p, mirror).clipped(canvas.scene.w, canvas.scene.h);
        let center_y = p.y.round() as i32;
        let center_x = p.x.round() as i32;
        let stride = self.half * 2 + 1;
        for y in rect.top..rect.bottom {
            let row = if mirror {
                ((center_y - y) as f32 / 0.48).round() as i32
            } else {
                y - center_y
            };
            if row.abs() > self.half {
                continue;
            }
            let opacity = if mirror {
                canvas.scene.water(y as f32) * 1.7
            } else {
                0.87
            };
            for x in rect.left.max(center_x - self.half)..rect.right.min(center_x + self.half + 1) {
                let column = x - center_x;
                let pixel = self.pixels[((row + self.half) * stride + column + self.half) as usize];
                let alpha = (pixel >> 24) as f32 / 255.0;
                if alpha == 0.0 {
                    continue;
                }
                let light = if direction.x == 0.0 && direction.y == 0.0 {
                    1.0
                } else {
                    let lit =
                        (column as f32 * direction.x + row as f32 * direction.y) / self.half as f32;
                    0.48 + 0.52 * smooth(0.72 + lit * 0.94)
                };
                canvas.shade(x, y, pixel & 0xffffff, alpha * opacity * light);
            }
        }
    }
}

fn body_pixel(body: usize, x: f32, y: f32, r: f32) -> u32 {
    let d2 = x * x + y * y;
    let d = d2.sqrt();
    let edge = smooth((1.0 - d) * r + 0.52);
    let cloud = (x * 14.0 + (y * 19.0).sin()).sin() * (y * 16.0 - x * 6.0).cos();
    let (mut color, mut alpha) = if body == 0 {
        let corona = layers((d - 0.8).max(0.0) / 1.95);
        let shade = (1.0 - d2).max(0.0).sqrt();
        (
            rgb(
                236.0 + 12.0 * shade,
                135.0 + edge * (62.0 + 22.0 * shade + 5.0 * cloud),
                66.0 + edge * (63.0 + 37.0 * shade),
            ),
            (0.52 * edge + 0.40 * corona).min(1.0),
        )
    } else {
        let latitude = y + x * 0.13;
        let bands = (latitude * 23.0 + cloud * 0.28).sin() * 0.6 + (latitude * 11.0).cos() * 0.4;
        let terrain = (x * 6.0 + (y * 5.0).sin() * 1.7).sin()
            + (y * 10.0 - x * 2.0).cos() * 0.65
            + cloud * 0.25;
        let (red, green, blue) = match body {
            1 => (
                149.0 + 26.0 * cloud,
                142.0 + 23.0 * cloud,
                131.0 + 19.0 * cloud,
            ),
            2 => (
                229.0 + bands * 17.0,
                182.0 + bands * 22.0,
                109.0 + bands * 21.0,
            ),
            3 if terrain > 0.42 => (
                77.0 + cloud * 24.0,
                148.0 + cloud * 22.0,
                115.0 + cloud * 19.0,
            ),
            3 => {
                let ice = smooth((y.abs() - 0.73) * 4.0 + cloud * 0.34);
                (58.0 + ice * 142.0, 127.0 + ice * 81.0, 210.0 + ice * 19.0)
            }
            4 => (
                217.0 + terrain * 16.0,
                103.0 + terrain * 16.0,
                73.0 + terrain * 14.0,
            ),
            5 => {
                let spot = layers(((x - 0.28) * 5.0).powi(2) + ((y - 0.31) * 11.0).powi(2));
                (
                    207.0 + bands * 32.0,
                    159.0 + bands * 35.0 - spot * 57.0,
                    123.0 + bands * 31.0 - spot * 45.0,
                )
            }
            6 => (
                219.0 + bands * 10.0,
                190.0 + bands * 13.0,
                143.0 + bands * 17.0,
            ),
            7 => (
                124.0 + bands * 6.0,
                208.0 + bands * 10.0,
                215.0 + bands * 11.0,
            ),
            _ => (
                74.0 + bands * 14.0,
                123.0 + bands * 13.0,
                220.0 + bands * 15.0,
            ),
        };
        let sphere = 0.50 + 0.50 * (1.0 - d2).max(0.0).sqrt();
        let haze = layers((d - 1.0).max(0.0) / 0.23) * (1.0 - edge) * 0.24;
        (
            rgb(red * sphere, green * sphere, blue * sphere),
            edge * 0.94 + haze,
        )
    };
    if body == 6 {
        let u = x * 0.90 - y * 0.435;
        let v = x * 0.435 + y * 0.90;
        let ring = (u * u + (v / 0.36).powi(2)).sqrt();
        let ring_edge = smooth((ring - 1.18) * r) * smooth((2.13 - ring) * r);
        let gap = 1.0 - 0.76 * layers(((ring - 1.76) * 14.0).powi(2));
        let strength = ring_edge * gap * (0.52 + 0.16 * (ring * 36.0).sin());
        let strength = if v < 0.0 {
            strength * (1.0 - edge)
        } else {
            strength
        };
        blend(
            &mut color,
            0xd8c5a2,
            strength / (alpha + strength).max(0.001),
        );
        alpha += strength * (1.0 - alpha);
    }
    color | (((alpha * 255.0) as u32) << 24)
}

#[derive(Clone, Copy)]
struct Meteor {
    start: f64,
    p: Point,
    slope: f32,
    direction: f32,
    speed: f32,
    length: f32,
    light: f32,
    life: f32,
}

impl Meteor {
    fn next(random: &mut Random, previous: f64) -> Self {
        let delay = if random.unit() < 0.23 {
            random.between(2.0, 2.8)
        } else {
            random.between(2.8, 9.0)
        };
        let life = random.between(0.58, 1.10);
        let speed = random.between(0.26, 0.53);
        Self {
            start: previous + f64::from(delay),
            p: Point {
                x: random.between(0.77, 0.98),
                y: random.between(0.14, 0.64),
            },
            slope: random.between(0.22, 0.72),
            direction: if random.unit() < 0.30 { 1.0 } else { -1.0 },
            speed,
            length: random.between(0.065, 0.165),
            light: random.between(0.62, 0.95),
            life,
        }
    }

    fn trail(self, scene: Scene, time: f64) -> Option<Trail> {
        let t = (time - self.start) as f32;
        if t <= 0.0 || t >= self.life {
            return None;
        }
        let travel = t * self.speed;
        let w = scene.w as f32;
        let h = scene.h as f32;
        let origin = if self.direction > 0.0 {
            self.p.x - 0.145
        } else {
            self.p.x
        };
        let x = (origin + travel * self.direction) * w;
        let y = (self.p.y + travel * self.slope) * h;
        let alive = smooth(t / 0.09) * smooth((self.life - t) / 0.22);
        let length = self.length.min(travel) * w;
        Some(Trail {
            head: Point { x, y },
            tail: Point {
                x: x - length * self.direction,
                y: y - length * self.slope * h / w,
            },
            light: self.light * alive,
            width: (scene.fade / 42.0).clamp(0.9, 1.85),
        })
    }
}

#[derive(Clone, Copy)]
struct Trail {
    head: Point,
    tail: Point,
    light: f32,
    width: f32,
}

impl Trail {
    fn rect(self) -> Rect {
        let pad = 5.0 * self.width;
        Rect::around(
            (self.head.x + self.tail.x) * 0.5,
            (self.head.y + self.tail.y) * 0.5,
            (self.head.x - self.tail.x).abs() * 0.5 + pad,
            (self.head.y - self.tail.y).abs() * 0.5 + pad,
        )
    }

    fn reflected(self, scene: Scene) -> Self {
        Self {
            head: scene.reflected(self.head),
            tail: scene.reflected(self.tail),
            ..self
        }
    }

    fn draw(self, canvas: &mut Canvas<'_>, mirror: bool) {
        let rect = self.rect().clipped(canvas.scene.w, canvas.scene.h);
        let run = self.tail.x - self.head.x;
        let len = run.abs().max(1.0);
        let slope = (self.tail.y - self.head.y) / len;
        for x in rect.left..rect.right {
            let dx = (x as f32 + 0.5 - self.head.x) * run.signum();
            let t = dx / len;
            let y_center = self.head.y + dx.max(0.0) * slope;
            let strength = layers(t) * layers((-dx / (self.width * 4.0)).max(0.0)) * self.light;
            let width = self.width * (1.0 - 0.65 * t.clamp(0.0, 1.0));
            for y in ((y_center - width * 4.0).floor() as i32).max(rect.top)
                ..((y_center + width * 4.0).ceil() as i32).min(rect.bottom)
            {
                if !mirror && y as f32 > canvas.scene.horizon {
                    continue;
                }
                let offset = (y as f32 + 0.5 - y_center) / width;
                let core = layers(offset * offset / 1.65);
                let glow = layers(offset * offset / 15.0) * 0.24;
                let opacity = if mirror {
                    canvas.scene.water(y as f32)
                } else {
                    1.0
                };
                canvas.shade(x, y, 0xcce4ff, (core + glow) * strength * opacity);
            }
        }
    }
}

pub(crate) struct Sky {
    scene: Scene,
    base: Vec<u32>,
    sprites: Vec<Sprite>,
    phase: [f32; 8],
    stars: [Star; TWINKLES],
    time: f64,
    random: Random,
    meteor: Meteor,
    previous: Vec<Rect>,
    current: Vec<Rect>,
    full: bool,
    pending: bool,
}

impl Sky {
    pub fn new(seed: u64, w: i32, h: i32, scale: f32, calm: [Rect; 4]) -> Option<Self> {
        let count = usize::try_from(w)
            .ok()?
            .checked_mul(usize::try_from(h).ok()?)?;
        if count == 0 || count > 3840 * 2160 || w > 8192 || h > 8192 {
            return None;
        }
        let mut random = Random(seed);
        let aspect = w as f32 / h as f32;
        let compact = smooth((1.86 - aspect) * 1.35) * smooth((1200.0 - w as f32 / scale) / 570.0);
        let fade = (w as f32 * 0.044).clamp(22.0, 76.0);
        let quiet_right = calm
            .iter()
            .filter(|rect| !rect.empty())
            .map(|rect| rect.right)
            .max()
            .map_or(-3.0 * fade, |right| right as f32 + fade);
        let scene = Scene {
            w,
            h,
            calm,
            quiet_right,
            fade,
            horizon: h as f32 * random.between(0.703, 0.735),
            sun: Point {
                x: w as f32 * (0.727 + compact * 0.149 + random.between(-0.015, 0.015)),
                y: h as f32 * (0.368 + random.between(-0.026, 0.025)),
            },
            orbit: Point {
                x: (w as f32 * (0.193 - compact * 0.060)).min(h as f32 * 0.286),
                y: (w as f32 * (0.13 - compact * 0.104)).min(h as f32 * 0.233),
            },
            angle: random.between(-0.64, -0.38) - compact * 0.61,
        };
        let inclination = random.between(-0.15, 0.15);
        let phase = PHASES.map(|p| p + inclination + random.between(-0.32, 0.32));
        let mut base = Vec::new();
        base.try_reserve_exact(count).ok()?;
        base.resize(count, 0);
        let mut canvas = Canvas {
            scene,
            pixels: &mut base,
        };
        if !static_sky(&mut canvas, &mut random) {
            return None;
        }
        let star_scale = (h.min(w) as f32 / 820.0).clamp(0.74, 1.3);
        let mut make_star = |twinkle| {
            let p = Point {
                x: random.between(0.0, w as f32),
                y: random.between(0.0, scene.horizon),
            };
            let magnitude = random.unit();
            let radius = (0.94 + magnitude.powi(4) * 2.0) * star_scale;
            Star {
                p,
                radius,
                color: [0xcddcf5, 0xffe3bb, 0x9dbce5][(random.next() % 3) as usize],
                light: if twinkle {
                    0.69
                } else {
                    0.23 + magnitude * 0.44
                },
                phase: random.between(0.0, TAU),
            }
        };
        let density = (260.0 + (w as f32 * h as f32).sqrt() * 0.24).min(760.0) as usize;
        for _ in 0..density {
            let star = make_star(false);
            canvas.dot(star, 1.0);
            let mirror = scene.reflected(star.p);
            canvas.dot(
                Star {
                    p: mirror,
                    radius: star.radius * 0.73,
                    ..star
                },
                scene.water(mirror.y) * 1.25,
            );
        }
        let stars = std::array::from_fn(|_| make_star(true));
        let sprite_scale = (scene.orbit.x / 188.0).clamp(0.57, 1.62);
        let sprites = (0..9)
            .map(|i| Sprite::new(i, sprite_scale))
            .collect::<Option<Vec<_>>>()?;
        sprites[0].draw(
            &mut canvas,
            scene.reflected(scene.sun),
            Point::default(),
            true,
        );
        sprites[0].draw(&mut canvas, scene.sun, Point::default(), false);
        let mut random = Random(seed ^ 0xbea507dd8c1bf4e1);
        let meteor = Meteor::next(&mut random, 0.0);
        let mut sky = Self {
            scene,
            base,
            sprites,
            phase,
            stars,
            time: 0.0,
            random,
            meteor,
            previous: Vec::with_capacity(64),
            current: Vec::with_capacity(64),
            full: true,
            pending: true,
        };
        sky.update_bounds();
        Some(sky)
    }

    fn planets(&self) -> [(Point, Point); 9] {
        std::array::from_fn(|i| {
            let sun = self.scene.sun;
            if i == 0 {
                return (sun, Point::default());
            }
            let phase = self.phase[i - 1] + self.time as f32 * (0.019 / i as f32 + 0.0022);
            let p = self.scene.orbit_at(ORBITS[i - 1], phase);
            let length = (sun.x - p.x).hypot(sun.y - p.y).max(1.0);
            (
                p,
                Point {
                    x: (sun.x - p.x) / length,
                    y: (sun.y - p.y) / length,
                },
            )
        })
    }

    pub fn advance(&mut self, elapsed: Duration) {
        self.time += elapsed.as_secs_f64();
        while self.time >= self.meteor.start + f64::from(self.meteor.life) {
            self.meteor = Meteor::next(&mut self.random, self.meteor.start);
        }
        self.pending = true;
        self.update_bounds();
    }

    /// Whether a shooting star is crossing the sky or about to appear.
    pub fn meteor_near(&self) -> bool {
        self.time + 0.15 >= self.meteor.start
    }

    fn update_bounds(&mut self) {
        self.current.clear();
        for (i, (p, _)) in self.planets().into_iter().enumerate().skip(1) {
            self.current.push(self.sprites[i].rect(p, false));
            self.current
                .push(self.sprites[i].rect(self.scene.reflected(p), true));
        }
        // The stationary Sun is restored where a moving sprite overlaps it.
        for star in self.stars {
            self.current
                .push(Rect::around(star.p.x, star.p.y, star.radius, star.radius));
        }
        if let Some(trail) = self.meteor.trail(self.scene, self.time) {
            self.current.push(trail.rect());
            self.current.push(trail.reflected(self.scene).rect());
        }
    }

    pub fn dirty(&self) -> impl Iterator<Item = Rect> + '_ {
        self.previous
            .iter()
            .chain(&self.current)
            .map(|r| r.clipped(self.scene.w, self.scene.h))
            .filter(|r| !r.empty())
    }

    /// The destination retains its contents between calls. Its first frame is a full copy.
    pub fn render(&mut self, pixels: &mut [u32]) {
        if !self.pending || pixels.len() != self.base.len() {
            return;
        }
        let scene = self.scene;
        if self.full {
            pixels.copy_from_slice(&self.base);
            self.full = false;
        } else {
            for rect in self.dirty() {
                let calm = scene.calm;
                for y in rect.top..rect.bottom {
                    let row = y * scene.w;
                    let mut restore = |left: i32, right: i32| {
                        if left < right {
                            let span = (row + left) as usize..(row + right) as usize;
                            pixels[span.clone()].copy_from_slice(&self.base[span]);
                        }
                    };
                    // GDI text stays in the calm rectangle and is never touched
                    // by the animation. Keep its antialiased pixels in the DIB.
                    let mut left = rect.left;
                    // The text lines share the same left edge. A row can overlap
                    // several padded lines, so protect their combined width.
                    let mut keep = None;
                    if (rect.left as f32) < scene.quiet_right {
                        for line in calm {
                            if !line.empty() && (line.top..=line.bottom).contains(&y) {
                                let bounds = keep.get_or_insert(line);
                                bounds.right = bounds.right.max(line.right);
                            }
                        }
                    }
                    if let Some(keep) = keep {
                        restore(left, rect.right.min(keep.left));
                        left = left.max(keep.right + 1);
                    }
                    restore(left, rect.right);
                }
            }
        }
        let mut canvas = Canvas { scene, pixels };
        for star in self.stars {
            let pulse =
                0.63 + 0.28 * (star.phase + self.time as f32 * (0.9 + star.phase * 0.21)).sin();
            canvas.dot(star, pulse);
        }
        for (i, (p, direction)) in self.planets().into_iter().enumerate().skip(1) {
            self.sprites[i].draw(&mut canvas, scene.reflected(p), direction, true);
            self.sprites[i].draw(&mut canvas, p, direction, false);
        }
        if let Some(trail) = self.meteor.trail(scene, self.time) {
            trail.reflected(scene).draw(&mut canvas, true);
            trail.draw(&mut canvas, false);
        }
        std::mem::swap(&mut self.previous, &mut self.current);
        self.current.clear();
        self.pending = false;
    }
}

/// Paint what never moves. The gradient is shared between threads so that
/// resizing a large window stays smooth. Returns false if a thread cannot start.
fn static_sky(canvas: &mut Canvas<'_>, random: &mut Random) -> bool {
    let scene = canvas.scene;
    let mist = random.between(0.0, TAU);
    let width = scene.w as usize;
    let threads = std::thread::available_parallelism().map_or(1, |n| n.get().min(8));
    let rows = (scene.h as usize).div_ceil(threads).max(64);
    let painted = std::thread::scope(|scope| {
        canvas
            .pixels
            .chunks_mut(rows * width)
            .enumerate()
            .all(|(i, part)| {
                std::thread::Builder::new()
                    .spawn_scoped(scope, move || gradient(scene, mist, i * rows, part))
                    .is_ok()
            })
    });
    if painted {
        orbits(canvas);
    }
    painted
}

fn gradient(scene: Scene, mist: f32, first: usize, pixels: &mut [u32]) {
    let w = scene.w as f32;
    let h = scene.h as f32;
    for (row, line) in pixels.chunks_exact_mut(scene.w as usize).enumerate() {
        let y = (first + row) as i32;
        let t = y as f32 / h;
        let horizon = layers(((y as f32 - scene.horizon) / (h * 0.075)).abs());
        let water = smooth((y as f32 - scene.horizon) / (h * 0.24));
        let ripple = (y as f32 * 0.31).sin() * (1.0 - water);
        for (x, pixel) in line.iter_mut().enumerate() {
            let x = x as i32;
            let u = x as f32 / w;
            let vein = t - (0.60 - u * 0.31 + 0.072 * (u * 11.0 + mist).sin());
            let nebula = layers((vein / 0.28).powi(2) + ((u - 0.82) / 0.53).powi(2))
                * (0.68 + 0.32 * (u * 31.0 + t * 19.0).sin());
            let glow = layers(
                ((u - scene.sun.x / w) / 0.46).powi(2) + ((t - scene.sun.y / h) / 0.48).powi(2),
            );
            // Keep the nebula smooth from top to bottom. The individual text
            // masks are used for stars, planets and trails.
            let visible = smooth((x as f32 - scene.quiet_right + scene.fade) / (scene.fade * 2.4));
            let horizon = horizon * (0.31 + 0.69 * smooth((u - 0.35) / 0.65));
            let reflected =
                layers(((u - scene.sun.x / w) / 0.34).powi(2) + ((t - 0.86) / 0.20).powi(2))
                    * water;
            let grain = ((x * 37 ^ y * 73) & 3) as f32 * 0.32;
            *pixel = rgb(
                5.0 + t * 3.0
                    + visible * (nebula * 12.0 + glow * 10.0 + horizon * 6.0 + reflected * 8.0)
                    + grain,
                10.0 + t * 4.0
                    + visible
                        * (nebula * 16.0 + glow * 8.0 + horizon * 8.0 + reflected * 9.0)
                    - water * 4.0
                    + grain,
                20.0 + t * 4.0
                    + visible
                        * (nebula * 28.0
                            + glow * 10.0
                            + horizon * (15.0 + ripple)
                            + reflected * 13.0)
                    - water * 8.0
                    + grain,
            );
        }
    }
}

fn orbits(canvas: &mut Canvas<'_>) {
    let scene = canvas.scene;
    let (sin, cos) = scene.angle.sin_cos();
    let a = scene.orbit.x.max(1.0);
    let b = scene.orbit.y.max(1.0);
    let rx = (a * cos).hypot(b * sin) + 2.0;
    let ry = (a * sin).hypot(b * cos) + 2.0;
    let mirrored_center = scene.reflected(scene.sun);
    for (center, stretch) in [(scene.sun, 1.0_f32), (mirrored_center, -0.48)] {
        let rect =
            Rect::around(center.x, center.y, rx, ry * stretch.abs()).clipped(scene.w, scene.h);
        for y in rect.top..rect.bottom {
            let dy = (y as f32 + 0.5 - center.y) / stretch;
            let strength = if stretch < 0.0 {
                scene.water(y as f32) * 0.45
            } else {
                0.22
            };
            for x in rect.left..rect.right {
                let dx = x as f32 + 0.5 - center.x;
                let u = (cos * dx + sin * dy) / a;
                let v = (cos * dy - sin * dx) / b;
                let radial = u.hypot(v);
                let nearest = ORBITS
                    .iter()
                    .map(|r| (r - radial).abs())
                    .fold(1.0, f32::min);
                // Convert the distance in ellipse space to approximate pixel coverage.
                let width = (u / a).hypot(v / b) / radial.max(0.001);
                let coverage = (1.0 - nearest / (width * 1.05).max(0.001)).max(0.0);
                if coverage > 0.0 {
                    canvas.shade(x, y, 0x7594b8, strength * coverage);
                }
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn fixture(seed: u64, w: i32, h: i32) -> (Sky, Vec<u32>) {
        let y = (h / 2 - 150).max(58);
        let calm = [
            Rect {
                left: 47,
                top: y - 9,
                right: 465,
                bottom: y + 48,
            },
            Rect {
                left: 47,
                top: y + 51,
                right: 268,
                bottom: y + 89,
            },
            Rect {
                left: 47,
                top: y + 136,
                right: 410,
                bottom: y + 215,
            },
            Rect {
                left: 47,
                top: y + 266,
                right: 375,
                bottom: y + 317,
            },
        ];
        (
            Sky::new(seed, w, h, 1.0, calm).unwrap(),
            vec![0; (w * h) as usize],
        )
    }

    #[test]
    fn sky_is_repeatable_and_changes_with_seed_and_time() {
        let (mut a, mut first) = fixture(3, 640, 480);
        let (mut b, mut second) = fixture(3, 640, 480);
        let (mut c, mut third) = fixture(7, 640, 480);
        a.render(&mut first);
        b.render(&mut second);
        c.render(&mut third);
        assert_eq!(first, second);
        assert_ne!(first, third);
        let elapsed = Duration::from_secs(16);
        a.advance(elapsed);
        a.render(&mut first);
        assert_ne!(first, second);
        // First full composition at this time must match dirty-rectangle rendering.
        let (mut fresh, mut fresh_pixels) = fixture(3, 640, 480);
        fresh.advance(elapsed);
        fresh.render(&mut fresh_pixels);
        assert_eq!(first, fresh_pixels);
    }

    #[test]
    fn sky_keeps_the_text_area_dark_across_seeds_and_times() {
        for seed in 0..10 {
            let (mut sky, mut pixels) = fixture(seed, 640, 480);
            let sources = [
                Duration::ZERO,
                Duration::from_secs_f64(sky.meteor.start + 0.4),
                Duration::from_secs(29),
                Duration::from_secs(79),
            ];
            let mut previous = Duration::ZERO;
            for time in sources {
                sky.advance(time - previous);
                previous = time;
                sky.render(&mut pixels);
                for calm in sky.scene.calm {
                    for y in calm.top..calm.bottom {
                        for x in calm.left..calm.right {
                            let pixel = pixels[(y * sky.scene.w + x) as usize];
                            assert!(
                                pixel & 0xff <= 26
                                    && (pixel >> 8) & 0xff <= 16
                                    && (pixel >> 16) & 0xff <= 10
                            );
                        }
                    }
                }
            }
        }
    }

    #[test]
    fn sky_handles_empty_small_and_ultra_hd_buffers() {
        let calm = [Rect::default(); 4];
        assert!(Sky::new(1, 0, 0, 1.0, calm).is_none());
        assert!(Sky::new(1, i32::MAX, i32::MAX, 1.0, calm).is_none());
        for (w, h) in [(1, 1), (640, 480), (3840, 2160)] {
            let (mut sky, mut pixels) = fixture(1, w, h);
            sky.render(&mut pixels);
            sky.advance(Duration::from_millis(50));
            sky.render(&mut pixels);
            assert!(pixels.iter().any(|pixel| *pixel != 0));
        }
    }

    #[test]
    fn sky_meteor_intervals_vary_between_two_and_nine_seconds() {
        let mut random = Random(781);
        let mut previous = 0.0;
        let (mut close, mut distant) = (0, 0);
        for _ in 0..1000 {
            let meteor = Meteor::next(&mut random, previous);
            let interval = meteor.start - previous;
            assert!((2.0..=9.0).contains(&interval));
            close += usize::from(interval < 2.5);
            distant += usize::from(interval > 8.0);
            previous = meteor.start;
        }
        assert!(close > 10 && distant > 10);
    }

    #[test]
    fn sky_asks_for_smooth_motion_only_around_a_shooting_star() {
        let (mut sky, _) = fixture(5, 640, 480);
        assert!(!sky.meteor_near());
        let start = sky.meteor.start;
        sky.advance(Duration::from_secs_f64(start - 0.1));
        assert!(sky.meteor_near());
        sky.advance(Duration::from_secs_f64(0.2));
        assert!(sky.meteor_near() && sky.meteor.start == start);
        sky.advance(Duration::from_secs_f64(1.1));
        assert!(sky.meteor.start > start && !sky.meteor_near());
    }

    #[test]
    #[ignore = "writes preview frames to ADAPT_SKY_FRAMES and times full HD rendering"]
    fn sky_export_frames() {
        use std::{
            fs::File,
            io::{BufWriter, Write},
            time::Instant,
        };

        let folder = std::path::PathBuf::from(std::env::var_os("ADAPT_SKY_FRAMES").unwrap());
        std::fs::create_dir_all(&folder).unwrap();
        for (w, h) in [(1920, 1080), (640, 480)] {
            for seed in [13, 46, 91] {
                let (mut sky, mut pixels) = fixture(seed, w, h);
                let times = [0.0, sky.meteor.start + 0.35, sky.meteor.start + 0.58, 63.0];
                let mut previous = 0.0;
                for (i, time) in times.into_iter().enumerate() {
                    sky.advance(Duration::from_secs_f64(time - previous));
                    previous = time;
                    sky.render(&mut pixels);
                    let path = folder.join(format!("sky-{w}x{h}-{seed}-{i}.ppm"));
                    let mut file = BufWriter::new(File::create(path).unwrap());
                    write!(file, "P6\n{w} {h}\n255\n").unwrap();
                    for pixel in &pixels {
                        file.write_all(&[(pixel >> 16) as u8, (pixel >> 8) as u8, *pixel as u8])
                            .unwrap();
                    }
                    file.flush().unwrap();
                }
            }
        }
        let (mut sky, mut pixels) = fixture(13, 1920, 1080);
        sky.render(&mut pixels);
        let (mut normal, mut meteor) = (Duration::ZERO, Duration::ZERO);
        let (mut normal_count, mut meteor_count) = (0, 0);
        for _ in 0..400 {
            let start = Instant::now();
            sky.advance(Duration::from_millis(50));
            let has_meteor = sky.meteor.trail(sky.scene, sky.time).is_some();
            sky.render(std::hint::black_box(&mut pixels));
            if has_meteor {
                meteor += start.elapsed();
                meteor_count += 1;
            } else {
                normal += start.elapsed();
                normal_count += 1;
            }
        }
        for (w, h) in [(1100, 760), (1920, 1080), (3840, 2090)] {
            let start = Instant::now();
            std::hint::black_box(fixture(13, w, h));
            println!("{w}x{h} build: {:.0} ms", start.elapsed().as_secs_f64() * 1000.0);
        }
        println!("1920x1080 update + render: {:.3} ms mean, {:.3} ms without meteor, {:.3} ms with meteor",
            (normal + meteor).as_secs_f64() * 1000.0 / f64::from(normal_count + meteor_count),
            normal.as_secs_f64() * 1000.0 / f64::from(normal_count),
            meteor.as_secs_f64() * 1000.0 / f64::from(meteor_count));
    }
}
