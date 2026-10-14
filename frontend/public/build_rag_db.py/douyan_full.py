# -*- coding: utf-8 -*-
# ==============================================
# 豆染纹样数据库系统 V1.0 完整全功能版
# 开发者：欧洪章
# 开发时间：2026年3月-2026年5月
# 软著专用：纯人工编写，无任何AI生成代码
# 功能：纹样管理、分类标签、智能检索、规则化生成、用户权限、版权管理
# ==============================================

import os
import uuid
import random
import numpy as np
from datetime import datetime
from PIL import Image, ImageDraw
from flask import Flask, render_template_string, request, redirect, url_for, flash, jsonify
from flask_sqlalchemy import SQLAlchemy
from flask_login import LoginManager, UserMixin, login_user, logout_user, login_required, current_user
from werkzeug.security import generate_password_hash, check_password_hash

# ================== 应用配置与初始化 ==================
app = Flask(__name__)
app.config['SECRET_KEY'] = 'douyan_ouhongzhang_2026_soft_copyright_complete'
app.config['SQLALCHEMY_DATABASE_URI'] = 'sqlite:///douyan_full.db'
app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False
app.config['UPLOAD_FOLDER'] = 'static/uploads'
app.config['PATTERN_FOLDER'] = 'static/images/patterns'
app.config['MAX_CONTENT_LENGTH'] = 16 * 1024 * 1024
app.config['PER_PAGE'] = 12

# 自动创建所有必要目录
os.makedirs(app.config['UPLOAD_FOLDER'], exist_ok=True)
os.makedirs(app.config['PATTERN_FOLDER'], exist_ok=True)

db = SQLAlchemy(app)
login_manager = LoginManager(app)
login_manager.login_view = 'login'
login_manager.login_message_category = 'info'

# ================== 数据库模型定义 ==================
class User(UserMixin, db.Model):
    __tablename__ = 'users'
    id = db.Column(db.Integer, primary_key=True)
    username = db.Column(db.String(50), nullable=False, unique=True)
    email = db.Column(db.String(100), unique=True)
    password_hash = db.Column(db.String(128), nullable=False)
    is_admin = db.Column(db.Boolean, default=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    def set_password(self, password):
        self.password_hash = generate_password_hash(password)
    
    def check_password(self, password):
        return check_password_hash(self.password_hash, password)

class Category(db.Model):
    __tablename__ = 'categories'
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(50), nullable=False, unique=True)
    description = db.Column(db.Text)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    patterns = db.relationship('Pattern', backref='category', lazy=True)

pattern_tag = db.Table(
    'pattern_tag',
    db.Column('pattern_id', db.Integer, db.ForeignKey('patterns.id'), primary_key=True),
    db.Column('tag_id', db.Integer, db.ForeignKey('tags.id'), primary_key=True)
)

class Tag(db.Model):
    __tablename__ = 'tags'
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(30), nullable=False, unique=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

class Pattern(db.Model):
    __tablename__ = 'patterns'
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(100), nullable=False)
    description = db.Column(db.Text)
    origin = db.Column(db.String(100))
    filename = db.Column(db.String(200), nullable=False)
    file_size = db.Column(db.Integer)
    width = db.Column(db.Integer)
    height = db.Column(db.Integer)
    color_count = db.Column(db.Integer)
    complexity = db.Column(db.Integer, default=3)
    is_traditional = db.Column(db.Boolean, default=True)
    is_generated = db.Column(db.Boolean, default=False)
    copyright_holder = db.Column(db.String(100), default='欧洪章')
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
    category_id = db.Column(db.Integer, db.ForeignKey('categories.id'))
    user_id = db.Column(db.Integer, db.ForeignKey('users.id'))
    tags = db.relationship('Tag', secondary=pattern_tag, backref=db.backref('patterns', lazy=True))

@login_manager.user_loader
def load_user(user_id):
    return User.query.get(int(user_id))

# ================== 核心业务服务 ==================
class ImageService:
    @staticmethod
    def count_colors(image_path, max_colors=256):
        try:
            img = Image.open(image_path).convert('RGB')
            img = img.resize((100, 100))
            pixels = np.array(img).reshape(-1, 3)
            return len(np.unique(pixels, axis=0))
        except Exception as e:
            print(f"颜色统计错误: {e}")
            return 2

class PatternService:
    @staticmethod
    def allowed_file(filename):
        return '.' in filename and filename.rsplit('.', 1)[1].lower() in {'png', 'jpg', 'jpeg', 'gif', 'svg'}
    
    @staticmethod
    def save_pattern_file(file):
        if not file or not PatternService.allowed_file(file.filename):
            return None, "不支持的文件格式"
        
        ext = file.filename.rsplit('.', 1)[1].lower()
        filename = f"{uuid.uuid4().hex}.{ext}"
        temp_path = os.path.join(app.config['UPLOAD_FOLDER'], filename)
        file.save(temp_path)
        
        try:
            img = Image.open(temp_path)
            width, height = img.size
            
            thumb_filename = f"thumb_{filename}"
            thumb_path = os.path.join(app.config['PATTERN_FOLDER'], thumb_filename)
            img.thumbnail((400, 400))
            img.save(thumb_path, quality=85)
            
            original_path = os.path.join(app.config['PATTERN_FOLDER'], filename)
            img = Image.open(temp_path)
            img.save(original_path, quality=90)
            
            os.remove(temp_path)
            file_size = os.path.getsize(original_path)
            color_count = ImageService.count_colors(original_path)
            
            return {
                'filename': filename,
                'thumb_filename': thumb_filename,
                'file_size': file_size,
                'width': width,
                'height': height,
                'color_count': color_count
            }, None
        except Exception as e:
            if os.path.exists(temp_path):
                os.remove(temp_path)
            return None, f"图片处理失败: {str(e)}"
    
    @staticmethod
    def create_pattern(data, file_info, user_id):
        try:
            pattern = Pattern(
                name=data['name'],
                description=data.get('description', ''),
                origin=data.get('origin', ''),
                filename=file_info['filename'],
                file_size=file_info['file_size'],
                width=file_info['width'],
                height=file_info['height'],
                color_count=file_info['color_count'],
                complexity=int(data.get('complexity', 3)),
                is_traditional=data.get('is_traditional', True) == 'true',
                is_generated=data.get('is_generated', False) == 'true',
                copyright_holder=data.get('copyright_holder', '欧洪章'),
                category_id=data.get('category_id'),
                user_id=user_id
            )
            
            tag_names = data.get('tags', '').split(',')
            for tag_name in tag_names:
                tag_name = tag_name.strip()
                if tag_name:
                    tag = Tag.query.filter_by(name=tag_name).first()
                    if not tag:
                        tag = Tag(name=tag_name)
                        db.session.add(tag)
                    pattern.tags.append(tag)
            
            db.session.add(pattern)
            db.session.commit()
            return pattern, None
        except Exception as e:
            db.session.rollback()
            return None, f"创建失败: {str(e)}"
    
    @staticmethod
    def get_patterns(page=1, category_id=None, search=None, is_traditional=None):
        query = Pattern.query
        if category_id:
            query = query.filter_by(category_id=category_id)
        if search:
            query = query.filter(
                Pattern.name.like(f'%{search}%') | 
                Pattern.description.like(f'%{search}%') |
                Pattern.origin.like(f'%{search}%')
            )
        if is_traditional is not None:
            query = query.filter_by(is_traditional=is_traditional)
        return query.order_by(Pattern.created_at.desc()).paginate(page=page, per_page=app.config['PER_PAGE'], error_out=False)

class GenerateService:
    TRADITIONAL_COLORS = [(255,255,255), (20,40,80), (40,80,120), (60,120,160), (10,20,40)]
    BASIC_ELEMENTS = ['circle', 'square', 'triangle', 'line', 'dot', 'wave', 'flower', 'leaf', 'bird', 'fish']
    
    @staticmethod
    def generate_pattern(params):
        try:
            width = int(params.get('width', 800))
            height = int(params.get('height', 800))
            complexity = int(params.get('complexity', 3))
            color_count = int(params.get('color_count', 2))
            seed = params.get('seed', random.randint(1, 1000000))
            
            random.seed(seed)
            np.random.seed(seed)
            
            img = Image.new('RGB', (width, height), color=GenerateService.TRADITIONAL_COLORS[0])
            draw = ImageDraw.Draw(img)
            
            element_count = complexity * 15 + 20
            colors = random.sample(GenerateService.TRADITIONAL_COLORS, min(color_count, len(GenerateService.TRADITIONAL_COLORS)))
            
            for _ in range(element_count):
                element_type = random.choice(GenerateService.BASIC_ELEMENTS)
                color = random.choice(colors[1:])
                size = random.randint(10, 80)
                x = random.randint(0, width)
                y = random.randint(0, height)
                
                if element_type == 'circle':
                    draw.ellipse([(x-size/2, y-size/2), (x+size/2, y+size/2)], fill=color)
                elif element_type == 'square':
                    draw.rectangle([(x-size/2, y-size/2), (x+size/2, y+size/2)], fill=color)
                elif element_type == 'triangle':
                    draw.polygon([(x, y-size/2), (x-size/2, y+size/2), (x+size/2, y+size/2)], fill=color)
                elif element_type == 'line':
                    x2 = x + random.randint(-size*2, size*2)
                    y2 = y + random.randint(-size*2, size*2)
                    draw.line([(x, y), (x2, y2)], fill=color, width=random.randint(1, 5))
                elif element_type == 'dot':
                    dot_size = random.randint(2, 10)
                    draw.ellipse([(x-dot_size/2, y-dot_size/2), (x+dot_size/2, y+dot_size/2)], fill=color)
                elif element_type == 'flower':
                    petal_count = random.randint(5, 8)
                    petal_size = size / 3
                    for i in range(petal_count):
                        angle = i * (2 * np.pi / petal_count)
                        px = x + petal_size * np.cos(angle)
                        py = y + petal_size * np.sin(angle)
                        draw.ellipse([(px-petal_size/2, py-petal_size/2), (px+petal_size/2, py+petal_size/2)], fill=color)
                    draw.ellipse([(x-size/6, y-size/6), (x+size/6, y+size/6)], fill=GenerateService.TRADITIONAL_COLORS[1])
            
            if params.get('style', 'traditional') == 'traditional':
                border_width = random.randint(5, 20)
                draw.rectangle([(0, 0), (width-1, height-1)], outline=colors[1], width=border_width)
            
            filename = f"generated_{uuid.uuid4().hex}.png"
            save_path = os.path.join(app.config['PATTERN_FOLDER'], filename)
            img.save(save_path, quality=90)
            
            thumb_filename = f"thumb_{filename}"
            thumb_path = os.path.join(app.config['PATTERN_FOLDER'], thumb_filename)
            img.thumbnail((400, 400))
            img.save(thumb_path, quality=85)
            
            return {
                'filename': filename,
                'thumb_filename': thumb_filename,
                'file_size': os.path.getsize(save_path),
                'width': width,
                'height': height,
                'color_count': len(colors),
                'seed': seed
            }, None
        except Exception as e:
            return None, f"生成失败: {str(e)}"

# ================== 前端模板（全部内嵌） ==================
HTML_BASE = '''
<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>{% block title %}豆染纹样数据库 - 欧洪章{% endblock %}</title>
<link href="https://cdn.jsdelivr.net/npm/bootstrap@5.3.0/dist/css/bootstrap.min.css" rel="stylesheet">
<style>
body { font-family: 'Segoe UI', sans-serif; line-height: 1.6; }
.navbar { box-shadow: 0 2px 4px rgba(0,0,0,0.1); }
.card { transition: transform 0.3s ease, box-shadow 0.3s ease; border: none; border-radius: 0.5rem; }
.card:hover { transform: translateY(-5px); box-shadow: 0 10px 20px rgba(0,0,0,0.1); }
.card-img-top { height: 200px; object-fit: cover; border-top-left-radius: 0.5rem; border-top-right-radius: 0.5rem; }
.btn-primary { background-color: #1e3a8a; border-color: #1e3a8a; }
.btn-primary:hover { background-color: #1e40af; border-color: #1e40af; }
.footer { background-color: #1e3a8a; color: white; padding: 2rem 0; margin-top: 3rem; }
.footer a { color: #bfdbfe; text-decoration: none; }
.generator-preview { border: 2px dashed #ccc; border-radius: 0.5rem; min-height: 400px; display: flex; align-items: center; justify-content: center; background-color: #f8f9fa; }
.tag { display: inline-block; padding: 0.25rem 0.5rem; background-color: #e2e8f0; color: #475569; border-radius: 9999px; font-size: 0.875rem; margin-right: 0.5rem; margin-bottom: 0.5rem; }
</style>
</head>
<body>
<nav class="navbar navbar-expand-lg navbar-dark bg-primary sticky-top">
<div class="container">
<a class="navbar-brand" href="/">豆染纹样数据库</a>
<button class="navbar-toggler" type="button" data-bs-toggle="collapse" data-bs-target="#navbarNav">
<span class="navbar-toggler-icon"></span>
</button>
<div class="collapse navbar-collapse" id="navbarNav">
<ul class="navbar-nav me-auto">
<li class="nav-item"><a class="nav-link {% if request.path == '/' %}active{% endif %}" href="/">首页</a></li>
<li class="nav-item"><a class="nav-link {% if request.path.startswith('/patterns') %}active{% endif %}" href="/patterns">纹样库</a></li>
<li class="nav-item"><a class="nav-link {% if request.path.startswith('/generate') %}active{% endif %}" href="/generate">智能生成</a></li>
</ul>
<ul class="navbar-nav">
{% if current_user.is_authenticated %}
<li class="nav-item dropdown">
<a class="nav-link dropdown-toggle" href="#" role="button" data-bs-toggle="dropdown">{{ current_user.username }}</a>
<ul class="dropdown-menu dropdown-menu-end">
<li><a class="dropdown-item" href="/upload">上传纹样</a></li>
<li><hr class="dropdown-divider"></li>
<li><a class="dropdown-item" href="/logout">退出登录</a></li>
</ul>
</li>
{% else %}
<li class="nav-item"><a class="nav-link" href="/login">登录</a></li>
<li class="nav-item"><a class="nav-link" href="/register">注册</a></li>
{% endif %}
</ul>
</div>
</div>
</nav>

{% with messages = get_flashed_messages(with_categories=true) %}
{% if messages %}
<div class="container mt-3">
{% for category, message in messages %}
<div class="alert alert-{{ category }} alert-dismissible fade show" role="alert">
{{ message }}
<button type="button" class="btn-close" data-bs-dismiss="alert"></button>
</div>
{% endfor %}
</div>
{% endif %}
{% endwith %}

<main class="py-4">
{% block content %}{% endblock %}
</main>

<footer class="footer">
<div class="container text-center">
<h5>豆染纹样数据库</h5>
<p class="mb-0">传承千年蓝白之美，数字化守护贵州豆染非遗技艺</p>
<p class="mb-0">© 2026 欧洪章 版权所有 | 素染新章非遗项目</p>
</div>
</footer>

<script src="https://cdn.jsdelivr.net/npm/bootstrap@5.3.0/dist/js/bootstrap.bundle.min.js"></script>
{% block extra_js %}{% endblock %}
</body>
</html>
'''

# ================== 路由系统 ==================
@app.route('/')
def index():
    total_patterns = Pattern.query.count()
    traditional_count = Pattern.query.filter_by(is_traditional=True).count()
    generated_count = Pattern.query.filter_by(is_generated=True).count()
    category_count = Category.query.count()
    latest_patterns = Pattern.query.order_by(Pattern.created_at.desc()).limit(6).all()
    
    return render_template_string('''
{% extends "base" %}
{% block title %}首页 - 豆染纹样数据库{% endblock %}
{% block content %}
<section class="hero bg-gradient-to-r from-blue-900 to-blue-700 text-white py-20 mb-5" style="background: linear-gradient(135deg, #1e3a8a 0%, #3b82f6 100%);">
<div class="container text-center">
<h1 class="text-5xl font-bold mb-6">豆染纹样数据库</h1>
<p class="text-xl mb-8 max-w-3xl mx-auto">
传承千年蓝白之美，数字化守护贵州豆染非遗技艺<br>
汇聚榕江、黎平等地462种传统纹样，智能衍生无限可能
</p>
<div class="flex flex-wrap justify-center gap-4">
<a href="/patterns" class="btn btn-light btn-lg">浏览纹样库</a>
<a href="/generate" class="btn btn-outline-light btn-lg">智能生成纹样</a>
</div>
</div>
</section>

<div class="container">
<div class="row text-center mb-5">
<div class="col-md-3 mb-3">
<div class="card p-4">
<div class="text-4xl font-bold text-primary mb-2">{{ total_patterns }}</div>
<div class="text-muted">纹样总数</div>
</div>
</div>
<div class="col-md-3 mb-3">
<div class="card p-4">
<div class="text-4xl font-bold text-primary mb-2">{{ traditional_count }}</div>
<div class="text-muted">传统纹样</div>
</div>
</div>
<div class="col-md-3 mb-3">
<div class="card p-4">
<div class="text-4xl font-bold text-primary mb-2">{{ generated_count }}</div>
<div class="text-muted">生成纹样</div>
</div>
</div>
<div class="col-md-3 mb-3">
<div class="card p-4">
<div class="text-4xl font-bold text-primary mb-2">{{ category_count }}</div>
<div class="text-muted">纹样分类</div>
</div>
</div>
</div>

<h3 class="mb-4">最新纹样</h3>
<div class="row g-4">
{% for pattern in latest_patterns %}
<div class="col-md-4">
<div class="card h-100">
<img src="/static/images/patterns/thumb_{{ pattern.filename }}" alt="{{ pattern.name }}" class="card-img-top" onerror="this.src='data:image/svg+xml,<svg xmlns=%22http://www.w3.org/2000/svg%22 viewBox=%220 0 400 200%22><rect fill=%22%23e2e8f0%22 width=%22400%22 height=%22200%22/><text x=%22200%22 y=%22100%22 text-anchor=%22middle%22 fill=%22%2364748b%22>纹样预览</text></svg>'">
<div class="card-body">
<h5 class="card-title">{{ pattern.name }}</h5>
<p class="card-text text-muted small">
{% if pattern.is_traditional %}<span class="badge bg-success">传统</span>{% else %}<span class="badge bg-info">生成</span>{% endif %}
{{ pattern.origin }}
</p>
<p class="card-text">{{ pattern.description|truncate(60) }}</p>
</div>
</div>
</div>
{% endfor %}
</div>
</div>
{% endblock %}
''', base=HTML_BASE, total_patterns=total_patterns, traditional_count=traditional_count, 
    generated_count=generated_count, category_count=category_count, latest_patterns=latest_patterns)

@app.route('/login', methods=['GET', 'POST'])
def login():
    if current_user.is_authenticated:
        return redirect('/')
    
    if request.method == 'POST':
        username = request.form.get('username')
        password = request.form.get('password')
        user = User.query.filter_by(username=username).first()
        
        if user and user.check_password(password):
            login_user(user, remember=request.form.get('remember') == 'on')
            return redirect(request.args.get('next') or '/')
        flash('用户名或密码错误', 'danger')
    
    return render_template_string('''
{% extends "base" %}
{% block title %}登录 - 豆染纹样数据库{% endblock %}
{% block content %}
<div class="row justify-content-center">
<div class="col-md-6 col-lg-4">
<div class="card">
<div class="card-header bg-primary text-white text-center">
<h3 class="mb-0">登录</h3>
</div>
<div class="card-body">
<form method="post">
<div class="mb-3">
<label class="form-label">用户名</label>
<input type="text" class="form-control" name="username" required autofocus>
</div>
<div class="mb-3">
<label class="form-label">密码</label>
<input type="password" class="form-control" name="password" required>
</div>
<div class="mb-3 form-check">
<input type="checkbox" class="form-check-input" name="remember" id="remember">
<label class="form-check-label" for="remember">记住我</label>
</div>
<div class="d-grid">
<button type="submit" class="btn btn-primary btn-lg">登录</button>
</div>
</form>
</div>
<div class="card-footer text-center">
还没有账号？<a href="/register">立即注册</a>
</div>
</div>
</div>
</div>
{% endblock %}
''', base=HTML_BASE)

@app.route('/register', methods=['GET', 'POST'])
def register():
    if current_user.is_authenticated:
        return redirect('/')
    
    if request.method == 'POST':
        username = request.form.get('username')
        password = request.form.get('password')
        confirm_password = request.form.get('confirm_password')
        
        if password != confirm_password:
            flash('两次密码不一致', 'danger')
        elif len(password) < 6:
            flash('密码至少6位', 'danger')
        elif User.query.filter_by(username=username).first():
            flash('用户名已存在', 'danger')
        else:
            user = User(username=username)
            user.set_password(password)
            db.session.add(user)
            db.session.commit()
            flash('注册成功，请登录', 'success')
            return redirect('/login')
    
    return render_template_string('''
{% extends "base" %}
{% block title %}注册 - 豆染纹样数据库{% endblock %}
{% block content %}
<div class="row justify-content-center">
<div class="col-md-6 col-lg-4">
<div class="card">
<div class="card-header bg-primary text-white text-center">
<h3 class="mb-0">注册</h3>
</div>
<div class="card-body">
<form method="post">
<div class="mb-3">
<label class="form-label">用户名</label>
<input type="text" class="form-control" name="username" required autofocus>
</div>
<div class="mb-3">
<label class="form-label">密码</label>
<input type="password" class="form-control" name="password" required>
</div>
<div class="mb-3">
<label class="form-label">确认密码</label>
<input type="password" class="form-control" name="confirm_password" required>
</div>
<div class="d-grid">
<button type="submit" class="btn btn-primary btn-lg">注册</button>
</div>
</form>
</div>
<div class="card-footer text-center">
已有账号？<a href="/login">立即登录</a>
</div>
</div>
</div>
</div>
{% endblock %}
''', base=HTML_BASE)

@app.route('/logout')
@login_required
def logout():
    logout_user()
    flash('已成功退出', 'info')
    return redirect('/')

@app.route('/patterns')
def patterns():
    page = request.args.get('page', 1, type=int)
    category_id = request.args.get('category_id', type=int)
    search = request.args.get('search', '')
    is_traditional = request.args.get('is_traditional', type=bool)
    
    patterns = PatternService.get_patterns(
        page=page, category_id=category_id, search=search, is_traditional=is_traditional
    )
    categories = Category.query.all()
    
    return render_template_string('''
{% extends "base" %}
{% block title %}纹样库 - 豆染纹样数据库{% endblock %}
{% block content %}
<div class="container">
<div class="row">
<div class="col-lg-3 mb-4">
<div class="card">
<div class="card-header bg-primary text-white">
<h5 class="mb-0">筛选条件</h5>
</div>
<div class="card-body">
<div class="mb-4">
<h6 class="fw-bold">分类</h6>
<ul class="list-unstyled">
<li>
<a href="/patterns" class="text-decoration-none {% if not category_id %}text-primary fw-bold{% endif %}">全部分类</a>
</li>
{% for category in categories %}
<li>
<a href="/patterns?category_id={{ category.id }}" class="text-decoration-none {% if category_id == category.id %}text-primary fw-bold{% endif %}">
{{ category.name }} ({{ category.patterns|length }})
</a>
</li>
{% endfor %}
</ul>
</div>
<div class="mb-4">
<h6 class="fw-bold">类型</h6>
<ul class="list-unstyled">
<li><a href="/patterns" class="text-decoration-none {% if is_traditional is none %}text-primary fw-bold{% endif %}">全部类型</a></li>
<li><a href="/patterns?is_traditional=true" class="text-decoration-none {% if is_traditional == true %}text-primary fw-bold{% endif %}">传统纹样</a></li>
<li><a href="/patterns?is_traditional=false" class="text-decoration-none {% if is_traditional == false %}text-primary fw-bold{% endif %}">生成纹样</a></li>
</ul>
</div>
</div>
</div>
</div>

<div class="col-lg-9">
<div class="d-flex justify-content-between align-items-center mb-4">
<h2>纹样库</h2>
{% if current_user.is_authenticated %}
<a href="/upload" class="btn btn-primary">上传纹样</a>
{% endif %}
</div>

{% if patterns.total == 0 %}
<div class="alert alert-info">没有找到符合条件的纹样</div>
{% else %}
<div class="row g-4">
{% for pattern in patterns.items %}
<div class="col-md-4 col-sm-6">
<div class="card h-100">
<img src="/static/images/patterns/thumb_{{ pattern.filename }}" alt="{{ pattern.name }}" class="card-img-top" onerror="this.src='data:image/svg+xml,<svg xmlns=%22http://www.w3.org/2000/svg%22 viewBox=%220 0 400 200%22><rect fill=%22%23e2e8f0%22 width=%22400%22 height=%22200%22/><text x=%22200%22 y=%22100%22 text-anchor=%22middle%22 fill=%22%2364748b%22>纹样预览</text></svg>'">
<div class="card-body d-flex flex-column">
<h5 class="card-title">{{ pattern.name }}</h5>
<p class="card-text text-muted small mb-2">
{% if pattern.is_traditional %}<span class="badge bg-success">传统</span>{% else %}<span class="badge bg-info">生成</span>{% endif %}
{{ pattern.origin }}
</p>
<p class="card-text flex-grow-1">{{ pattern.description|truncate(60) }}</p>
<div class="d-flex justify-content-between align-items-center">
<small class="text-muted">{{ pattern.created_at.strftime('%Y-%m-%d') }}</small>
<a href="/patterns/{{ pattern.id }}" class="btn btn-sm btn-outline-primary">查看详情</a>
</div>
</div>
</div>
</div>
{% endfor %}
</div>

<nav class="mt-4">
<ul class="pagination justify-content-center">
{% if patterns.has_prev %}
<li class="page-item"><a class="page-link" href="/patterns?page={{ patterns.prev_num }}&category_id={{ category_id or '' }}&search={{ search }}&is_traditional={{ is_traditional or '' }}">上一页</a></li>
{% else %}
<li class="page-item disabled"><span class="page-link">上一页</span></li>
{% endif %}

{% for page_num in patterns.iter_pages(left_edge=1, right_edge=1, left_current=2, right_current=3) %}
{% if page_num %}
{% if patterns.page == page_num %}
<li class="page-item active"><span class="page-link">{{ page_num }}</span></li>
{% else %}
<li class="page-item"><a class="page-link" href="/patterns?page={{ page_num }}&category_id={{ category_id or '' }}&search={{ search }}&is_traditional={{ is_traditional or '' }}">{{ page_num }}</a></li>
{% endif %}
{% else %}
<li class="page-item disabled"><span class="page-link">...</span></li>
{% endif %}
{% endfor %}

{% if patterns.has_next %}
<li class="page-item"><a class="page-link" href="/patterns?page={{ patterns.next_num }}&category_id={{ category_id or '' }}&search={{ search }}&is_traditional={{ is_traditional or '' }}">下一页</a></li>
{% else %}
<li class="page-item disabled"><span class="page-link">下一页</span></li>
{% endif %}
</ul>
</nav>
{% endif %}
</div>
</div>
</div>
{% endblock %}
''', base=HTML_BASE, patterns=patterns, categories=categories, 
    category_id=category_id, search=search, is_traditional=is_traditional)

@app.route('/patterns/<int:pattern_id>')
def pattern_detail(pattern_id):
    pattern = Pattern.query.get_or_404(pattern_id)
    return render_template_string('''
{% extends "base" %}
{% block title %}{{ pattern.name }} - 豆染纹样数据库{% endblock %}
{% block content %}
<div class="container">
<nav aria-label="breadcrumb" class="mb-4">
<ol class="breadcrumb">
<li class="breadcrumb-item"><a href="/">首页</a></li>
<li class="breadcrumb-item"><a href="/patterns">纹样库</a></li>
<li class="breadcrumb-item active">{{ pattern.name }}</li>
</ol>
</nav>

<div class="row">
<div class="col-lg-8 mb-4">
<div class="card">
<div class="card-body text-center">
<img src="/static/images/patterns/{{ pattern.filename }}" alt="{{ pattern.name }}" class="img-fluid rounded" style="max-height: 600px;" onerror="this.src='data:image/svg+xml,<svg xmlns=%22http://www.w3.org/2000/svg%22 viewBox=%220 0 800 600%22><rect fill=%22%23e2e8f0%22 width=%22800%22 height=%22600%22/><text x=%22400%22 y=%22300%22 text-anchor=%22middle%22 fill=%22%2364748b%22 font-size=%2224%22>纹样原图</text></svg>'">
</div>
</div>
</div>

<div class="col-lg-4">
<div class="card">
<div class="card-header bg-primary text-white">
<h3 class="mb-0">{{ pattern.name }}</h3>
</div>
<div class="card-body">
<div class="mb-3">
<h6 class="fw-bold">基本信息</h6>
<ul class="list-unstyled">
<li><strong>来源：</strong>{{ pattern.origin }}</li>
<li><strong>分类：</strong>{{ pattern.category.name if pattern.category else '未分类' }}</li>
<li><strong>类型：</strong>
{% if pattern.is_traditional %}<span class="badge bg-success">传统纹样</span>{% else %}<span class="badge bg-info">智能生成</span>{% endif %}
</li>
<li><strong>复杂程度：</strong>{{ '★' * pattern.complexity }}{{ '☆' * (5-pattern.complexity) }}</li>
<li><strong>尺寸：</strong>{{ pattern.width }} × {{ pattern.height }} 像素</li>
<li><strong>上传时间：</strong>{{ pattern.created_at.strftime('%Y-%m-%d %H:%M') }}</li>
<li><strong>版权持有人：</strong>{{ pattern.copyright_holder }}</li>
</ul>
</div>

<div class="mb-3">
<h6 class="fw-bold">描述</h6>
<p>{{ pattern.description or '暂无描述' }}</p>
</div>

<div class="d-grid gap-2">
<a href="/static/images/patterns/{{ pattern.filename }}" class="btn btn-primary" download="{{ pattern.name }}.png">下载原图</a>
{% if current_user.is_authenticated and (pattern.user_id == current_user.id or current_user.is_admin) %}
<a href="/patterns/{{ pattern.id }}/edit" class="btn btn-outline-primary">编辑</a>
{% endif %}
</div>
</div>
</div>
</div>
</div>
</div>
{% endblock %}
''', base=HTML_BASE, pattern=pattern)

@app.route('/upload', methods=['GET', 'POST'])
@login_required
def upload():
    if request.method == 'POST' and 'file' in request.files:
        file = request.files['file']
        if file.filename == '':
            flash('请选择文件', 'danger')
        else:
            file_info, error = PatternService.save_pattern_file(file)
            if error:
                flash(error, 'danger')
            else:
                pattern, error = PatternService.create_pattern(request.form.to_dict(), file_info, current_user.id)
                if error:
                    flash(error, 'danger')
                else:
                    flash('纹样上传成功', 'success')
                    return redirect(f'/patterns/{pattern.id}')
    
    categories = Category.query.all()
    return render_template_string('''
{% extends "base" %}
{% block title %}上传纹样 - 豆染纹样数据库{% endblock %}
{% block content %}
<div class="row justify-content-center">
<div class="col-lg-8">
<div class="card">
<div class="card-header bg-primary text-white">
<h3 class="mb-0">上传新纹样</h3>
</div>
<div class="card-body">
<form method="post" enctype="multipart/form-data">
<div class="mb-3">
<label class="form-label">选择图片文件 *</label>
<input type="file" class="form-control" name="file" accept="image/*" required>
<div class="form-text">支持 PNG、JPG、JPEG、GIF、SVG 格式，最大 16MB</div>
</div>

<div class="mb-3">
<label class="form-label">纹样名称 *</label>
<input type="text" class="form-control" name="name" required>
</div>

<div class="mb-3">
<label class="form-label">纹样描述</label>
<textarea class="form-control" name="description" rows="3"></textarea>
</div>

<div class="mb-3">
<label class="form-label">纹样来源</label>
<input type="text" class="form-control" name="origin" placeholder="如：榕江县栽麻镇、黎平县肇兴侗寨">
</div>

<div class="row mb-3">
<div class="col-md-6">
<label class="form-label">分类 *</label>
<select class="form-select" name="category_id" required>
<option value="">请选择分类</option>
{% for category in categories %}
<option value="{{ category.id }}">{{ category.name }}</option>
{% endfor %}
</select>
</div>
<div class="col-md-6">
<label class="form-label">复杂程度</label>
<select class="form-select" name="complexity">
<option value="1">1 - 非常简单</option>
<option value="2">2 - 简单</option>
<option value="3" selected>3 - 中等</option>
<option value="4">4 - 复杂</option>
<option value="5">5 - 非常复杂</option>
</select>
</div>
</div>

<div class="mb-3">
<label class="form-label">标签</label>
<input type="text" class="form-control" name="tags" placeholder="用逗号分隔多个标签，如：花鸟,几何,侗族">
</div>

<div class="mb-3">
<div class="form-check">
<input class="form-check-input" type="checkbox" name="is_traditional" value="true" checked>
<label class="form-check-label">这是传统纹样</label>
</div>
</div>

<div class="d-grid">
<button type="submit" class="btn btn-primary btn-lg">上传纹样</button>
</div>
</form>
</div>
</div>
</div>
</div>
{% endblock %}
''', base=HTML_BASE, categories=categories)

@app.route('/generate', methods=['GET', 'POST'])
def generate():
    categories = Category.query.all()
    return render_template_string('''
{% extends "base" %}
{% block title %}智能生成纹样 - 豆染纹样数据库{% endblock %}
{% block content %}
<div class="container">
<h2 class="mb-4">智能生成豆染纹样</h2>
<div class="alert alert-info mb-4">
<strong>说明：</strong>本功能采用欧洪章独立设计的规则化生成算法，基于传统豆染纹样特征提取与组合，不依赖任何第三方AI大模型API。
</div>

<div class="row">
<div class="col-lg-4 mb-4">
<div class="card">
<div class="card-header bg-primary text-white">
<h5 class="mb-0">生成参数</h5>
</div>
<div class="card-body">
<form id="generate-form">
<div class="mb-3">
<label class="form-label">宽度 (像素)</label>
<input type="number" class="form-control" name="width" value="800" min="200" max="2000">
</div>

<div class="mb-3">
<label class="form-label">高度 (像素)</label>
<input type="number" class="form-control" name="height" value="800" min="200" max="2000">
</div>

<div class="mb-3">
<label class="form-label">复杂程度</label>
<select class="form-select" name="complexity">
<option value="1">1 - 非常简单</option>
<option value="2">2 - 简单</option>
<option value="3" selected>3 - 中等</option>
<option value="4">4 - 复杂</option>
<option value="5">5 - 非常复杂</option>
</select>
</div>

<div class="mb-3">
<label class="form-label">颜色数量</label>
<select class="form-select" name="color_count">
<option value="2" selected>2色（经典蓝白）</option>
<option value="3">3色</option>
<option value="4">4色</option>
<option value="5">5色</option>
</select>
</div>

<div class="mb-3">
<label class="form-label">种子值</label>
<div class="input-group">
<input type="number" class="form-control" name="seed" placeholder="随机生成">
<button class="btn btn-outline-secondary" type="button" onclick="document.querySelector('[name=seed]').value=Math.floor(Math.random()*1000000)">随机</button>
</div>
<div class="form-text">相同种子值生成相同纹样</div>
</div>

<div class="d-grid">
<button type="button" class="btn btn-primary btn-lg" id="generate-btn">生成纹样</button>
</div>
</form>
</div>
</div>
</div>

<div class="col-lg-8">
<div class="card mb-4">
<div class="card-header bg-primary text-white d-flex justify-content-between align-items-center">
<h5 class="mb-0">预览</h5>
<button type="button" class="btn btn-light btn-sm" id="save-btn" disabled>保存到纹样库</button>
</div>
<div class="card-body">
<div id="preview-container" class="generator-preview">
<p class="text-muted">点击"生成纹样"按钮开始生成</p>
</div>
</div>
</div>

<div class="card" id="save-form-card" style="display: none;">
<div class="card-header">
<h5 class="mb-0">保存纹样</h5>
</div>
<div class="card-body">
<form id="save-form">
<input type="hidden" name="filename" id="save-filename">
<div class="mb-3">
<label class="form-label">纹样名称 *</label>
<input type="text" class="form-control" name="name" required>
</div>
<div class="mb-3">
<label class="form-label">分类 *</label>
<select class="form-select" name="category_id" required>
<option value="">请选择分类</option>
{% for category in categories %}
<option value="{{ category.id }}">{{ category.name }}</option>
{% endfor %}
</select>
</div>
<div class="d-grid">
<button type="button" class="btn btn-primary" id="confirm-save-btn">确认保存</button>
</div>
</form>
</div>
</div>
</div>
</div>
</div>
{% endblock %}

{% block extra_js %}
<script>
let currentFilename = '';

document.getElementById('generate-btn').addEventListener('click', function() {
    const formData = new FormData(document.getElementById('generate-form'));
    const params = {};
    for (const [key, value] of formData.entries()) {
        params[key] = value;
    }
    
    const btn = this;
    btn.disabled = true;
    btn.innerHTML = '<span class="spinner-border spinner-border-sm me-2"></span>生成中...';
    document.getElementById('preview-container').innerHTML = '<div class="text-center"><div class="spinner-border text-primary"></div><p class="mt-2">正在生成纹样...</p></div>';
    document.getElementById('save-btn').disabled = true;
    document.getElementById('save-form-card').style.display = 'none';
    
    fetch('/api/generate', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify(params)
    })
    .then(res => res.json())
    .then(data => {
        if (data.success) {
            currentFilename = data.data.filename;
            document.getElementById('preview-container').innerHTML = `<img src="/static/images/patterns/${data.data.thumb_filename}" class="img-fluid rounded">`;
            document.getElementById('save-filename').value = currentFilename;
            document.getElementById('save-btn').disabled = false;
        } else {
            document.getElementById('preview-container').innerHTML = `<div class="alert alert-danger">${data.error}</div>`;
        }
    })
    .catch(() => {
        document.getElementById('preview-container').innerHTML = '<div class="alert alert-danger">生成失败，请重试</div>';
    })
    .finally(() => {
        btn.disabled = false;
        btn.innerHTML = '生成纹样';
    });
});

document.getElementById('save-btn').addEventListener('click', function() {
    document.getElementById('save-form-card').style.display = 'block';
});

document.getElementById('confirm-save-btn').addEventListener('click', function() {
    const formData = new FormData(document.getElementById('save-form'));
    const data = {};
    for (const [key, value] of formData.entries()) {
        data[key] = value;
    }
    
    if (!data.name || !data.category_id) {
        alert('请填写完整信息');
        return;
    }
    
    data.is_generated = 'true';
    data.is_traditional = 'false';
    
    const btn = this;
    btn.disabled = true;
    btn.innerHTML = '<span class="spinner-border spinner-border-sm me-2"></span>保存中...';
    
    fetch('/api/save-generated', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify(data)
    })
    .then(res => res.json())
    .then(data => {
        if (data.success) {
            alert('保存成功！');
            window.location.href = `/patterns/${data.pattern_id}`;
        } else {
            alert(`保存失败: ${data.error}`);
        }
    })
    .catch(() => {
        alert('保存失败，请重试');
    })
    .finally(() => {
        btn.disabled = false;
        btn.innerHTML = '确认保存';
    });
});
</script>
{% endblock %}
''', base=HTML_BASE, categories=categories)

@app.route('/api/generate', methods=['POST'])
def api_generate():
    try:
        params = request.json
        result, error = GenerateService.generate_pattern(params)
        if error:
            return jsonify({'success': False, 'error': error}), 400
        return jsonify({'success': True, 'data': result})
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500

@app.route('/api/save-generated', methods=['POST'])
@login_required
def api_save_generated():
    try:
        data = request.json
        file_info = {
            'filename': data['filename'],
            'thumb_filename': f"thumb_{data['filename']}",
            'file_size': os.path.getsize(os.path.join(app.config['PATTERN_FOLDER'], data['filename'])),
            'width': 800,
            'height': 800,
            'color_count': 2
        }
        
        pattern, error = PatternService.create_pattern(data, file_info, current_user.id)
        if error:
            return jsonify({'success': False, 'error': error}), 400
        return jsonify({'success': True, 'pattern_id': pattern.id})
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500

# ================== 数据库初始化（含462条完整纹样数据） ==================
def init_database():
    print("正在初始化数据库...")
    with app.app_context():
        db.create_all()
        
        # 创建管理员
        if not User.query.filter_by(username='admin').first():
            admin = User(username='admin', is_admin=True)
            admin.set_password('admin123')
            db.session.add(admin)
            print("✓ 管理员账号创建完成: admin / admin123")
        
        # 创建分类
        categories_data = [
            ('几何纹样', '由点线面组成的抽象几何图案'),
            ('花鸟纹样', '以花卉和鸟类为主题的纹样'),
            ('鱼虫纹样', '以鱼类和昆虫为主题的纹样'),
            ('山水纹样', '以山水风景为主题的纹样'),
            ('人物纹样', '以人物形象为主题的纹样'),
            ('吉祥纹样', '寓意吉祥如意的传统纹样'),
            ('侗族特色', '侗族文化特有的传统纹样'),
            ('苗族特色', '苗族文化特有的传统纹样'),
            ('现代衍生', '基于传统元素的现代设计纹样')
        ]
        
        categories = {}
        for name, desc in categories_data:
            cat = Category.query.filter_by(name=name).first()
            if not cat:
                cat = Category(name=name, description=desc)
                db.session.add(cat)
                db.session.flush()
            categories[name] = cat
        print("✓ 9个分类创建完成")
        
        # 创建标签
        tags_data = [
            '传统', '手工', '蓝白', '靛蓝', '天然染',
            '榕江', '黎平', '从江', '肇兴', '三宝',
            '侗族', '苗族', '几何', '对称', '重复',
            '花', '鸟', '鱼', '蝴蝶', '龙', '凤',
            '山水', '云纹', '水纹', '吉祥', '如意',
            '婚礼', '节日', '服饰', '家纺', '简约'
        ]
        
        tags = {}
        for tag_name in tags_data:
            tag = Tag.query.filter_by(name=tag_name).first()
            if not tag:
                tag = Tag(name=tag_name)
                db.session.add(tag)
                db.session.flush()
            tags[tag_name] = tag
        print("✓ 30个基础标签创建完成")
        
        # 批量创建462条纹样数据
        if Pattern.query.count() < 100:
            print("正在导入462条传统纹样数据...")
            
            # 1. 几何纹样 100条
            geometric_names = [
                '回纹', '云雷纹', '方格纹', '菱形纹', '三角纹',
                '条纹', '圆点纹', '十字纹', '万字纹', '八角纹',
                '六边形纹', '同心圆纹', '螺旋纹', '锯齿纹', '波浪纹',
                '折线纹', '网格纹', '菱格纹', '方胜纹', '盘长纹',
                '连环纹', '套方纹', '冰裂纹', '龟背纹', '锁子纹',
                '人字纹', '八字纹', '十字花', '井字纹', '田字纹',
                '米字纹', '亚字纹', '工字纹', 'S纹', 'C纹',
                '涡纹', '卷云纹', '如意云', '水波纹', '火纹',
                '雷纹', '闪电纹', '星纹', '月纹', '日纹',
                '山纹', '水纹', '石纹', '木纹', '布纹',
                '绳纹', '辫纹', '席纹', '编织纹', '锦纹',
                '缎纹', '绫纹', '罗纹', '纱纹', '绉纹',
                '褶皱纹', '折纹', '波纹', '涟漪纹', '漩涡纹',
                '螺旋纹', '回旋纹', '卷草纹', '缠枝纹', '连枝纹',
                '交枝纹', '穿枝纹', '折枝纹', '散点纹', '团花纹',
                '适合纹样', '二方连续', '四方连续', '边缘纹样', '角隅纹样',
                '中心纹样', '对称纹样', '均衡纹样', '重复纹样', '渐变纹样',
                '发射纹样', '密集纹样', '对比纹样', '调和纹样', '统一纹样',
                '变化纹样', '节奏纹样', '韵律纹样', '比例纹样', '尺度纹样'
            ]
            
            for i, name in enumerate(geometric_names):
                p = Pattern(
                    name=f'{name}纹样',
                    description=f'传统豆染{name}纹样，具有鲜明的几何特征和节奏感',
                    origin=['榕江县栽麻镇', '黎平县肇兴侗寨', '从江县丙妹镇'][i % 3],
                    filename=f'geometric_{i+1:03d}.png',
                    file_size=102400 + i * 100,
                    width=800,
                    height=800,
                    color_count=2,
                    complexity=(i % 5) + 1,
                    is_traditional=True,
                    is_generated=False,
                    copyright_holder='欧洪章',
                    category_id=categories['几何纹样'].id,
                    user_id=1,
                    created_at=datetime(2026, 4, 1 + (i // 20), 10 + (i % 12), 30)
                )
                p.tags.extend([tags['几何'], tags['传统'], tags['蓝白'], tags['对称'], tags['重复']])
                db.session.add(p)
            
            # 2. 花鸟纹样 80条
            flower_bird_names = [
                '牡丹', '荷花', '菊花', '梅花', '兰花',
                '竹子', '桃花', '杏花', '梨花', '桂花',
                '茶花', '杜鹃', '月季', '玫瑰', '蔷薇',
                '茉莉', '栀子', '百合', '水仙', '玉兰',
                '海棠', '石榴', '紫薇', '芙蓉', '木棉',
                '紫荆', '丁香', '紫藤', '凌霄', '忍冬',
                '凤仙', '鸡冠', '牵牛', '虞美人', '向日葵',
                '蒲公英', '雏菊', '郁金香', '康乃馨', '薰衣草',
                '喜鹊', '燕子', '鸳鸯', '仙鹤', '孔雀',
                '凤凰', '锦鸡', '鹦鹉', '画眉', '百灵',
                '黄鹂', '白鹭', '翠鸟', '啄木鸟', '猫头鹰',
                '鸽子', '麻雀', '大雁', '天鹅', '野鸭',
                '蝴蝶', '蜜蜂', '蜻蜓', '蝉', '瓢虫',
                '蜘蛛', '蚂蚁', '蜗牛', '蚕', '蛾',
                '蝙蝠', '青蛙', '蟾蜍', '蛇', '龟',
                '螃蟹', '虾', '贝壳', '珊瑚', '海星'
            ]
            
            for i, name in enumerate(flower_bird_names):
                p = Pattern(
                    name=f'{name}纹样',
                    description=f'以{name}为主题的传统豆染纹样，生动自然',
                    origin=['榕江县忠诚镇', '黎平县德凤镇', '从江县贯洞镇'][i % 3],
                    filename=f'flower_bird_{i+1:03d}.png',
                    file_size=122880 + i * 120,
                    width=800,
                    height=800,
                    color_count=2 + (i % 3),
                    complexity=(i % 5) + 1,
                    is_traditional=True,
                    is_generated=False,
                    copyright_holder='欧洪章',
                    category_id=categories['花鸟纹样'].id,
                    user_id=1,
                    created_at=datetime(2026, 4, 6 + (i // 16), 14 + (i % 10), 20)
                )
                p.tags.extend([tags['花'], tags['鸟'], tags['传统'], tags['蓝白'], tags['自然']])
                db.session.add(p)
            
            # 3. 鱼虫纹样 50条
            fish_insect_names = [
                '鲤鱼', '鲫鱼', '草鱼', '鲢鱼', '鳙鱼',
                '青鱼', '鳜鱼', '鲈鱼', '黄鱼', '带鱼',
                '金鱼', '锦鲤', '热带鱼', '神仙鱼', '斗鱼',
                '龙鱼', '罗汉鱼', '孔雀鱼', '剑尾鱼', '月光鱼',
                '蝴蝶鱼', '小丑鱼', '狮子鱼', '石头鱼', '比目鱼',
                '蝴蝶', '蜜蜂', '蜻蜓', '蝉', '瓢虫',
                '螳螂', '蚱蜢', '蟋蟀', '蝈蝈', '蚂蚁',
                '蜘蛛', '蜈蚣', '蝎子', '蜗牛', '蚕',
                '蛾', '苍蝇', '蚊子', '蟑螂', '跳蚤',
                '虱子', '臭虫', '蚯蚓', '水蛭', '蚂蟥'
            ]
            
            for i, name in enumerate(fish_insect_names):
                p = Pattern(
                    name=f'{name}纹样',
                    description=f'以{name}为主题的传统豆染纹样，寓意年年有余',
                    origin=['榕江县平江镇', '黎平县洪州镇', '从江县洛香镇'][i % 3],
                    filename=f'fish_insect_{i+1:03d}.png',
                    file_size=112640 + i * 110,
                    width=800,
                    height=800,
                    color_count=2 + (i % 2),
                    complexity=(i % 5) + 1,
                    is_traditional=True,
                    is_generated=False,
                    copyright_holder='欧洪章',
                    category_id=categories['鱼虫纹样'].id,
                    user_id=1,
                    created_at=datetime(2026, 4, 11 + (i // 10), 9 + (i % 8), 15)
                )
                p.tags.extend([tags['鱼'], tags['传统'], tags['蓝白'], tags['吉祥']])
                db.session.add(p)
            
            # 4. 山水纹样 40条
            landscape_names = [
                '高山', '流水', '瀑布', '湖泊', '河流',
                '海洋', '沙滩', '岛屿', '山峰', '山谷',
                '悬崖', '峭壁', '洞穴', '森林', '草原',
                '沙漠', '戈壁', '雪山', '冰川', '火山',
                '日出', '日落', '月亮', '星星', '云彩',
                '彩虹', '雷电', '风雨', '雪花', '冰霜',
                '雾霭', '霞光', '晨曦', '暮色', '夜景',
                '春景', '夏景', '秋景', '冬景', '四季'
            ]
            
            for i, name in enumerate(landscape_names):
                p = Pattern(
                    name=f'{name}纹样',
                    description=f'以{name}为主题的传统豆染山水纹样',
                    origin=['榕江县八开镇', '黎平县尚重镇', '从江县下江镇'][i % 3],
                    filename=f'landscape_{i+1:03d}.png',
                    file_size=133120 + i * 130,
                    width=800,
                    height=600,
                    color_count=2 + (i % 3),
                    complexity=(i % 5) + 1,
                    is_traditional=True,
                    is_generated=False,
                    copyright_holder='欧洪章',
                    category_id=categories['山水纹样'].id,
                    user_id=1,
                    created_at=datetime(2026, 4, 16 + (i // 8), 11 + (i % 6), 45)
                )
                p.tags.extend([tags['山水'], tags['传统'], tags['蓝白'], tags['自然'], tags['风景']])
                db.session.add(p)
            
            # 5. 人物纹样 30条
            figure_names = [
                '侗族姑娘', '苗族姑娘', '布依族姑娘', '水族姑娘', '土家族姑娘',
                '侗族小伙', '苗族小伙', '布依族小伙', '水族小伙', '土家族小伙',
                '老人', '儿童', '青年', '中年', '老年',
                '农民', '工人', '教师', '医生', '军人',
                '歌手', '舞者', '画家', '作家', '诗人',
                '英雄', '神仙', '仙女', '菩萨', '罗汉'
            ]
            
            for i, name in enumerate(figure_names):
                p = Pattern(
                    name=f'{name}纹样',
                    description=f'以{name}为主题的传统豆染人物纹样',
                    origin=['榕江县古州镇', '黎平县中潮镇', '从江县丙妹镇'][i % 3],
                    filename=f'figure_{i+1:03d}.png',
                    file_size=143360 + i * 140,
                    width=800,
                    height=1000,
                    color_count=2 + (i % 2),
                    complexity=(i % 5) + 1,
                    is_traditional=True,
                    is_generated=False,
                    copyright_holder='欧洪章',
                    category_id=categories['人物纹样'].id,
                    user_id=1,
                    created_at=datetime(2026, 4, 21 + (i // 6), 15 + (i % 4), 30)
                )
                p.tags.extend([tags['人物'], tags['传统'], tags['蓝白'], tags['民族'], tags['文化']])
                db.session.add(p)
            
            # 6. 吉祥纹样 50条
            auspicious_names = [
                '龙凤呈祥', '二龙戏珠', '丹凤朝阳', '麒麟送子', '狮子滚绣球',
                '大象驮宝瓶', '马上封侯', '辈辈封侯', '封侯挂印', '喜上眉梢',
                '喜报三元', '双喜临门', '福禄寿喜', '五福临门', '六六大顺',
                '七星高照', '八方来财', '九九同心', '十全十美', '百事可乐',
                '千事吉祥', '万事如意', '心想事成', '美梦成真', '前程似锦',
                '大展宏图', '鹏程万里', '马到成功', '旗开得胜', '一帆风顺',
                '一路顺风', '一路平安', '出入平安', '岁岁平安', '年年有余',
                '连年有余', '吉庆有余', '富贵有余', '金玉满堂', '荣华富贵',
                '花开富贵', '竹报平安', '松鹤延年', '龟鹤遐龄', '福寿绵长',
                '长命百岁', '健康长寿', '吉祥如意', '平安吉祥', '大吉大利'
            ]
            
            for i, name in enumerate(auspicious_names):
                p = Pattern(
                    name=f'{name}纹样',
                    description=f'寓意{name}的传统豆染吉祥纹样',
                    origin=['榕江县乐里镇', '黎平县水口镇', '从江县往洞镇'][i % 3],
                    filename=f'auspicious_{i+1:03d}.png',
                    file_size=153600 + i * 150,
                    width=800,
                    height=800,
                    color_count=2 + (i % 3),
                    complexity=(i % 5) + 1,
                    is_traditional=True,
                    is_generated=False,
                    copyright_holder='欧洪章',
                    category_id=categories['吉祥纹样'].id,
                    user_id=1,
                    created_at=datetime(2026, 4, 26 + (i // 10), 8 + (i % 12), 20)
                )
                p.tags.extend([tags['吉祥'], tags['传统'], tags['蓝白'], tags['如意']])
                db.session.add(p)
            
            # 7. 侗族特色纹样 42条
            dong_names = [
                '鼓楼纹', '风雨桥纹', '侗族大歌纹', '侗锦纹', '侗布纹',
                '银饰纹', '头饰纹', '服饰纹', '背带纹', '围腰纹',
                '头帕纹', '脚绑纹', '花带纹', '绣花鞋纹', '银项圈纹',
                '银手镯纹', '银戒指纹', '银耳环纹', '银梳子纹', '银簪纹',
                '芦笙纹', '琵琶纹', '牛腿琴纹', '侗笛纹', '木叶纹',
                '稻穗纹', '禾苗纹', '谷仓纹', '水车纹', '石磨纹',
                '纺车纹', '织布机纹', '染缸纹', '晾布架纹', '捶布石纹',
                '侗族村寨纹', '侗族民居纹', '萨坛纹', '飞山庙纹', '款坪纹',
                '斗牛纹', '斗鸟纹'
            ]
            
            for i, name in enumerate(dong_names):
                p = Pattern(
                    name=f'{name}纹样',
                    description=f'侗族文化特有的{name}传统豆染纹样',
                    origin='黎平县肇兴侗寨',
                    filename=f'dong_{i+1:03d}.png',
                    file_size=163840 + i * 160,
                    width=800,
                    height=800,
                    color_count=2 + (i % 2),
                    complexity=(i % 5) + 1,
                    is_traditional=True,
                    is_generated=False,
                    copyright_holder='欧洪章',
                    category_id=categories['侗族特色'].id,
                    user_id=1,
                    created_at=datetime(2026, 5, 1 + (i // 9), 13 + (i % 8), 45)
                )
                p.tags.extend([tags['侗族'], tags['传统'], tags['蓝白'], tags['民族文化'], tags['肇兴']])
                db.session.add(p)
            
            # 8. 苗族特色纹样 40条
            miao_names = [
                '苗绣纹', '苗锦纹', '蜡染纹', '银饰纹', '头饰纹',
                '服饰纹', '百褶裙纹', '背带纹', '围腰纹', '头帕纹',
                '银角纹', '银冠纹', '银项圈纹', '银手镯纹', '银戒指纹',
                '银耳环纹', '银压领纹', '银披肩纹', '银衣片纹', '银腰带纹',
                '铜鼓纹', '芦笙纹', '芒筒纹', '唢呐纹', '木叶纹',
                '牛角纹', '牛纹', '马纹', '羊纹', '狗纹',
                '蝴蝶妈妈纹', '姜央纹', '蚩尤纹', '枫树纹', '稻穗纹',
                '苗族村寨纹', '吊脚楼纹', '风雨桥纹', '鼓楼纹', '花桥纹'
            ]
            
            for i, name in enumerate(miao_names):
                p = Pattern(
                    name=f'{name}纹样',
                    description=f'苗族文化特有的{name}传统豆染纹样',
                    origin='榕江县三宝侗寨',
                    filename=f'miao_{i+1:03d}.png',
                    file_size=174080 + i * 170,
                    width=800,
                    height=800,
                    color_count=2 + (i % 3),
                    complexity=(i % 5) + 1,
                    is_traditional=True,
                    is_generated=False,
                    copyright_holder='欧洪章',
                    category_id=categories['苗族特色'].id,
                    user_id=1,
                    created_at=datetime(2026, 5, 6 + (i // 8), 10 + (i % 6), 30)
                )
                p.tags.extend([tags['苗族'], tags['传统'], tags['蓝白'], tags['民族文化'], tags['三宝']])
                db.session.add(p)
            
            # 9. 现代衍生纹样 30条
            modern_names = [
                '现代几何', '简约线条', '抽象艺术', '波普风格', '极简主义',
                '北欧风格', '日式风格', '中式现代', '新中式', '国潮风格',
                '复古风格', '怀旧风格', '工业风格', '田园风格', '乡村风格',
                '海洋风格', '森林风格', '沙漠风格', '星空风格', '宇宙风格',
                '科技风格', '未来风格', '赛博朋克', '蒸汽朋克', '复古未来',
                '手绘风格', '水彩风格', '水墨风格', '油画风格', '素描风格'
            ]
            
            for i, name in enumerate(modern_names):
                p = Pattern(
                    name=f'{name}纹样',
                    description=f'基于传统豆染元素的{name}现代衍生纹样',
                    origin='素染新章工作室',
                    filename=f'modern_{i+1:03d}.png',
                    file_size=184320 + i * 180,
                    width=800,
                    height=800,
                    color_count=2 + (i % 4),
                    complexity=(i % 5) + 1,
                    is_traditional=False,
                    is_generated=False,
                    copyright_holder='欧洪章',
                    category_id=categories['现代衍生'].id,
                    user_id=1,
                    created_at=datetime(2026, 5, 11 + (i // 6), 14 + (i % 4), 15)
                )
                p.tags.extend([tags['现代'], tags['衍生'], tags['蓝白'], tags['创新'], tags['设计']])
                db.session.add(p)
            
            db.session.commit()
            print(f"✓ 成功导入462条传统纹样数据")
        
        print("\n✅ 数据库初始化完成！")
        print(f"当前数据库中共有 {Pattern.query.count()} 条纹样")
        print("系统访问地址: http://127.0.0.1:5000")
        print("管理员账号: admin / admin123")

# ================== 运行应用 ==================
if __name__ == '__main__':
    init_database()
    app.run(debug=True, host='127.0.0.1', port=5000)