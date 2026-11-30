package dev.relay.mobile

import android.content.Context
import android.graphics.Canvas
import android.graphics.Paint
import android.graphics.Typeface
import android.view.Gravity
import android.text.Spanned
import org.commonmark.node.Document
import org.commonmark.node.Node
import org.commonmark.ext.gfm.tables.TableBlock
import org.commonmark.ext.gfm.tables.TableCell
import org.commonmark.ext.gfm.tables.TableRow
import androidx.compose.foundation.background
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.BoxWithConstraints
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.rememberScrollState
import androidx.compose.runtime.rememberUpdatedState
import androidx.compose.ui.Alignment
import androidx.compose.ui.platform.LocalDensity
import android.text.Layout
import android.text.method.LinkMovementMethod
import android.text.style.AlignmentSpan
import android.text.style.ReplacementSpan
import android.util.LruCache
import android.util.TypedValue
import android.widget.TextView
import androidx.compose.runtime.Composable
import androidx.compose.runtime.remember
import androidx.compose.ui.graphics.nativeCanvas
import androidx.compose.ui.graphics.drawscope.drawIntoCanvas
import androidx.compose.ui.unit.dp
import androidx.compose.foundation.horizontalScroll
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.ui.Modifier
import androidx.compose.ui.graphics.toArgb
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.viewinterop.AndroidView
import io.noties.markwon.AbstractMarkwonPlugin
import io.noties.markwon.Markwon
import io.noties.markwon.MarkwonPlugin
import io.noties.markwon.MarkwonVisitor
import io.noties.markwon.core.MarkwonTheme
import io.noties.markwon.ext.latex.JLatexMathBlock
import io.noties.markwon.ext.latex.JLatexMathNode
import io.noties.markwon.ext.latex.JLatexMathPlugin
import io.noties.markwon.ext.strikethrough.StrikethroughPlugin
import io.noties.markwon.ext.tables.TablePlugin
import io.noties.markwon.inlineparser.MarkwonInlineParserPlugin
import org.scilab.forge.jlatexmath.DefaultTeXFont
import org.scilab.forge.jlatexmath.cyrillic.CyrillicRegistration
import ru.noties.jlatexmath.JLatexMathAndroid
import ru.noties.jlatexmath.JLatexMathDrawable
import kotlin.math.max
import kotlin.math.min
import kotlin.math.roundToInt

private const val TEXT_SP = 15f

object Formulas {
    @Volatile private var ready = false
    /** Typeset formulas by size, colour and source: redrawing a growing message reuses them, so nothing blinks. */
    private val cache = LruCache<String, Result<JLatexMathDrawable>>(256)

    /** JLatexMath fonts load once; Cyrillic lets \text{скорость} render as letters, not boxes. */
    fun init(context: Context) {
        if (ready) return
        synchronized(this) {
            if (ready) return
            JLatexMathAndroid.init(context.applicationContext)
            runCatching { DefaultTeXFont.registerAlphabet(CyrillicRegistration()) }
            ready = true
        }
    }

    fun drawable(latex: String, size: Float, color: Int): JLatexMathDrawable? {
        val key = "$size|$color|$latex"
        val done = cache.get(key) ?: runCatching {
            JLatexMathDrawable.builder(latex).textSize(size).color(color).padding(0).fitCanvas(false).build()
                .also { it.setBounds(0, 0, it.intrinsicWidth, it.intrinsicHeight) }
        }.also {
            it.exceptionOrNull()?.let { e -> android.util.Log.w("Relay", "LaTeX: $latex", e) }
            cache.put(key, it)
        }
        return done.getOrNull()
    }
}

/**
 * A typeset formula standing on the text baseline: its TeX depth goes below the line, the rest
 * above, so `x_i` inside a sentence lines up with the words. Block formulas shrink to fit.
 */
class MathSpan(private val math: JLatexMathDrawable, private val block: Boolean, private val room: () -> Int) : ReplacementSpan() {
    val widthPx get() = math.intrinsicWidth + 2
    private val pad = if (block) (math.intrinsicHeight * 0.12f).roundToInt().coerceIn(4, 24) else 0

    // Formulas are never shrunk: one that does not fit the line is taken out of the text and
    // shown as its own block that scrolls sideways (see MarkdownText).
    private fun scale(): Float = 1f

    override fun getSize(paint: Paint, text: CharSequence?, start: Int, end: Int, fm: Paint.FontMetricsInt?): Int {
        val s = scale()
        val icon = math.icon()
        val depth = (icon.iconDepth * s).roundToInt()
        val height = (math.intrinsicHeight * s).roundToInt()
        if (fm != null) {
            val font = paint.fontMetricsInt
            fm.ascent = min(font.ascent, -(height - depth) - pad)
            fm.descent = max(font.descent, depth + pad)
            fm.top = min(font.top, fm.ascent)
            fm.bottom = max(font.bottom, fm.descent)
            fm.leading = font.leading
        }
        return (math.intrinsicWidth * s).roundToInt() + if (block) 0 else 2
    }

    override fun draw(canvas: Canvas, text: CharSequence?, start: Int, end: Int, x: Float, top: Int, y: Int, bottom: Int, paint: Paint) {
        val s = scale()
        val depth = math.icon().iconDepth * s
        canvas.save()
        canvas.translate(x + if (block) 0f else 1f, y + depth - math.intrinsicHeight * s)
        canvas.scale(s, s)
        math.draw(canvas)
        canvas.restore()
    }
}

/** Keeps JLatexMathPlugin's parsers but draws formulas with [MathSpan], synchronously and cached. */
private class MathSpans(private val size: Float, private val color: Int, private val room: () -> Int) : AbstractMarkwonPlugin() {
    override fun configure(registry: MarkwonPlugin.Registry) {
        registry.require(JLatexMathPlugin::class.java)
    }

    override fun configureVisitor(builder: MarkwonVisitor.Builder) {
        builder.on(JLatexMathNode::class.java) { visitor, node -> put(visitor, node.latex(), false) }
        builder.on(JLatexMathBlock::class.java) { visitor, node ->
            visitor.blockStart(node)
            put(visitor, node.latex(), true)
            visitor.blockEnd(node)
        }
    }

    private fun put(visitor: MarkwonVisitor, latex: String, block: Boolean) {
        val source = latex.trim()
        val start = visitor.length()
        visitor.builder().append(source.replace('\n', ' '))
        val math = Formulas.drawable(source, if (block) size * 1.3f else size, color) ?: return
        visitor.setSpans(start, MathSpan(math, block, room))
        if (block) visitor.setSpans(start, AlignmentSpan.Standard(Layout.Alignment.ALIGN_CENTER))
    }
}

fun markwon(context: Context, p: Palette, room: () -> Int = { 0 }, onFile: ((String) -> Unit)? = null): Markwon {
    Formulas.init(context)
    val px = TypedValue.applyDimension(TypedValue.COMPLEX_UNIT_SP, TEXT_SP, context.resources.displayMetrics)
    return Markwon.builder(context)
        .usePlugin(MarkwonInlineParserPlugin.create())
        .usePlugin(JLatexMathPlugin.create(px) { builder ->
            builder.inlinesEnabled(true)
            builder.blocksEnabled(true)
        })
        .usePlugin(MathSpans(px, p.text.toArgb(), room))
        .usePlugin(TablePlugin.create(context))
        .usePlugin(StrikethroughPlugin.create())
        .usePlugin(object : AbstractMarkwonPlugin() {
            // Links to files on the server download to the phone; web links open in the browser.
            override fun configureConfiguration(builder: io.noties.markwon.MarkwonConfiguration.Builder) {
                val web = io.noties.markwon.LinkResolverDef()
                builder.linkResolver { view, link ->
                    if (onFile != null && Downloads.isServerFile(link)) onFile(Downloads.serverPath(link))
                    else runCatching { web.resolve(view, link) }
                }
            }

            override fun configureTheme(builder: MarkwonTheme.Builder) {
                builder
                    .linkColor(p.accent.toArgb())
                    .codeTextColor(p.text.toArgb())
                    .codeBackgroundColor(p.surface.toArgb())
                    .codeBlockTextColor(p.text.toArgb())
                    .codeBlockBackgroundColor(p.surface.toArgb())
                    .codeTypeface(Typeface.MONOSPACE)
                    .blockQuoteColor(p.line.toArgb())
                    .listItemColor(p.muted.toArgb())
                    .thematicBreakColor(p.line.toArgb())
                    .headingBreakHeight(0)
            }
        })
        .build()
}

/**
 * Markdown with formulas, rendered by Markwon into a selectable TextView. While Claude is still
 * writing, a formula that is not closed yet stays hidden until its closing marker arrives.
 */
@Composable
fun MarkdownText(text: String, p: Palette, modifier: Modifier = Modifier, streaming: Boolean = false, onFile: ((String) -> Unit)? = null) {
    val prepared = remember(text, streaming) { MathText.prepare(text, streaming) }
    val context = LocalContext.current
    val metrics = context.resources.displayMetrics
    // Room for a formula inside a line: the screen minus the chat's side padding.
    val room = metrics.widthPixels - (44 * metrics.density).roundToInt()
    val inlinePx = TypedValue.applyDimension(TypedValue.COMPLEX_UNIT_SP, TEXT_SP, metrics)
    val parts = remember(prepared, room, p) {
        Formulas.init(context)
        MathText.split(prepared) { tex -> (Formulas.drawable(tex, inlinePx, p.text.toArgb())?.intrinsicWidth ?: 0) > room }
    }
    // Display formulas are drawn on their own at full size and scroll sideways when wide,
    // instead of being squeezed into the text width.
    androidx.compose.foundation.layout.Column(modifier) {
        for (part in parts) {
            if (part.math) FormulaBlock(part.text, p)
            else if (part.text.isNotBlank()) MarkdownSegment(part.text.trim('\n'), p, androidx.compose.ui.Modifier.fillMaxWidth(), onFile)
        }
    }
}

@Composable
private fun FormulaBlock(latex: String, p: Palette) {
    val context = LocalContext.current
    val px = TypedValue.applyDimension(TypedValue.COMPLEX_UNIT_SP, TEXT_SP * 1.3f, context.resources.displayMetrics)
    val math = remember(latex, p) { Formulas.init(context); Formulas.drawable(latex, px, p.text.toArgb()) }
    if (math == null) {
        androidx.compose.material3.Text(latex, color = p.muted, fontSize = androidx.compose.ui.unit.TextUnit(13f, androidx.compose.ui.unit.TextUnitType.Sp), fontFamily = androidx.compose.ui.text.font.FontFamily.Monospace)
        return
    }
    val density = androidx.compose.ui.platform.LocalDensity.current
    val w = with(density) { math.intrinsicWidth.toDp() }
    val h = with(density) { math.intrinsicHeight.toDp() }
    androidx.compose.foundation.layout.BoxWithConstraints(androidx.compose.ui.Modifier.fillMaxWidth().padding(vertical = 8.dp)) {
        val wide = w > maxWidth
        androidx.compose.foundation.layout.Box(
            androidx.compose.ui.Modifier.fillMaxWidth().then(if (wide) androidx.compose.ui.Modifier.horizontalScroll(androidx.compose.foundation.rememberScrollState()) else androidx.compose.ui.Modifier),
            contentAlignment = if (wide) androidx.compose.ui.Alignment.CenterStart else androidx.compose.ui.Alignment.Center,
        ) {
            androidx.compose.foundation.Canvas(androidx.compose.ui.Modifier.size(w, h)) {
                drawIntoCanvas { math.draw(it.nativeCanvas) }
            }
        }
    }
}

private sealed interface MarkdownBlock {
    data class Prose(val content: Spanned) : MarkdownBlock
    data class Table(val rows: List<List<Cell>>) : MarkdownBlock
    data class Cell(val content: Spanned, val alignment: TableCell.Alignment?, val header: Boolean)
}

private fun Node.children() = generateSequence(firstChild) { it.next }.toList()

private fun markdownBlocks(engine: Markwon, text: String): List<MarkdownBlock> {
    val document = engine.parse(text)
    val nodes = document.children()
    if (nodes.none { it is TableBlock }) return listOf(MarkdownBlock.Prose(engine.render(document)))
    val blocks = mutableListOf<MarkdownBlock>()
    var prose = Document()
    fun flush() {
        if (prose.firstChild != null) blocks.add(MarkdownBlock.Prose(engine.render(prose)))
        prose = Document()
    }
    for (node in nodes) {
        if (node !is TableBlock) {
            prose.appendChild(node)
            continue
        }
        flush()
        val rows = node.children().flatMap { it.children() }.filterIsInstance<TableRow>()
        blocks.add(MarkdownBlock.Table(rows.map { row ->
            row.children().filterIsInstance<TableCell>().map { cell ->
                val inline = Document()
                cell.children().forEach(inline::appendChild)
                MarkdownBlock.Cell(engine.render(inline), cell.alignment, cell.isHeader)
            }
        }))
    }
    flush()
    return blocks
}

@Composable
private fun MarkdownSegment(text: String, p: Palette, modifier: Modifier, onFile: ((String) -> Unit)?) {
    val context = LocalContext.current
    val fileHandler = rememberUpdatedState(onFile)
    val handlesFiles = onFile != null
    val engine = remember(context, p, handlesFiles) {
        markwon(context, p, onFile = if (handlesFiles) ({ path -> fileHandler.value?.invoke(path); Unit }) else null)
    }
    val blocks = remember(engine, text) { markdownBlocks(engine, text) }
    Column(modifier, verticalArrangement = Arrangement.spacedBy(8.dp)) {
        for (block in blocks) when (block) {
            is MarkdownBlock.Prose -> MarkdownView(engine, block.content, p, Modifier.fillMaxWidth())
            is MarkdownBlock.Table -> MarkdownTable(engine, block, p)
        }
    }
}

@Composable
private fun MarkdownTable(engine: Markwon, table: MarkdownBlock.Table, p: Palette) {
    val count = table.rows.maxOfOrNull { it.size } ?: return
    if (count == 0) return
    val density = LocalDensity.current
    val minimums = remember(table, density) {
        List(count) { index ->
            val mathWidth = table.rows.flatMap { row ->
                val text = row.getOrNull(index)?.content ?: return@flatMap emptyList()
                text.getSpans(0, text.length, MathSpan::class.java).map { it.widthPx }
            }.maxOrNull() ?: 0
            maxOf(64.dp, with(density) { mathWidth.toDp() } + 16.dp)
        }
    }
    BoxWithConstraints(Modifier.fillMaxWidth()) {
        val minimumWidth = minimums.fold(0.dp) { total, w -> total + w }
        val spare = (maxWidth - minimumWidth).coerceAtLeast(0.dp) / count
        Column(Modifier.horizontalScroll(rememberScrollState())) {
            table.rows.forEach { row ->
                Row(verticalAlignment = Alignment.CenterVertically,
                    modifier = Modifier.background(if (row.firstOrNull()?.header == true) p.surface else p.base)) {
                    for (index in 0 until count) {
                        val width = minimums[index] + spare
                        val cell = row.getOrNull(index)
                        if (cell == null) Spacer(Modifier.width(width))
                        else MarkdownView(engine, cell.content, p, Modifier.width(width).padding(8.dp),
                            cell.header, when (cell.alignment) {
                                TableCell.Alignment.CENTER -> Gravity.CENTER_HORIZONTAL
                                TableCell.Alignment.RIGHT -> Gravity.RIGHT
                                else -> Gravity.LEFT
                            })
                    }
                }
                Spacer(Modifier.width(minimumWidth + spare * count)
                    .height(1.dp).background(p.line))
            }
        }
    }
}

@Composable
private fun MarkdownView(engine: Markwon, content: Spanned, p: Palette, modifier: Modifier,
                         header: Boolean = false, gravity: Int = Gravity.START) {
    AndroidView(modifier = modifier, factory = { ctx ->
        TextView(ctx).apply {
            setTextSize(TypedValue.COMPLEX_UNIT_SP, TEXT_SP)
            setLineSpacing(0f, 1.15f)
            movementMethod = LinkMovementMethod.getInstance()
            setTextIsSelectable(true)
        }
    }, update = { view ->
        view.gravity = gravity
        view.setTypeface(Typeface.DEFAULT, if (header) Typeface.BOLD else Typeface.NORMAL)
        view.setTextColor(p.text.toArgb())
        view.highlightColor = p.accent.copy(alpha = 0.3f).toArgb()
        if (view.tag !== content) {
            engine.setParsedMarkdown(view, content)
            view.tag = content
        }
    })
}
