const list = document.querySelector('#nodes')
const stale = () => document.querySelector('#preview')?.remove()
list.closest('form').addEventListener('input', stale)
let moving
for (const node of list.children) {
  node.ondragstart = event => {
    moving = node
    event.dataTransfer.setData('text/plain', node.textContent)
    node.classList.add('moving')
  }
  node.ondragend = () => {
    node.classList.remove('moving')
    moving = null
  }
  node.ondragover = event => event.preventDefault()
  node.ondrop = event => {
    event.preventDefault()
    if (!moving || moving === node) return
    const after = [...list.children].indexOf(moving) < [...list.children].indexOf(node)
    list.insertBefore(moving, after ? node.nextSibling : node)
    stale()
  }
  for (const button of node.querySelectorAll('button')) {
    button.onclick = () => {
      const up = button.dataset.shift === '-1'
      const sibling = up ? node.previousElementSibling : node.nextElementSibling
      if (sibling) {
        if (up) sibling.before(node)
        else sibling.after(node)
        button.focus()
        stale()
      }
    }
  }
}
